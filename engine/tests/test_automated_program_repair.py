"""
ASTRA Engine - Unit & Integration Tests for Gen 2 Phase 2 (Phase 12) APR

Tests AST Statement Pinpointing, Preconditioned Deterministic Mutators,
Patch Validation, Anti-Tampering, Zero-Observed-Regression Gate, and PR Dispatching.
"""

import pytest
import os
import tempfile
from uuid import uuid4

from engine.repair.ast_pinpointer import ASTPinpointer
from engine.repair.context import (
    FaultLocationSnapshot,
    RepairContext,
    RepairScope,
    compute_candidate_hash,
    compute_sha256_text,
)
from engine.repair.eligibility_policy import RepairEligibilityPolicy
from engine.repair.mutators import (
    BoundaryConditionMutator,
    HTTPExceptionWrapperMutator,
    KeyErrorGuardMutator,
    NullSafetyGuardMutator,
)
from engine.repair.patch_validator import PatchValidator
from engine.repair.pr_dispatcher import AutonomousPRDispatcher
from engine.repair.regression_gate import ZeroObservedRegressionGate
from engine.repair.sandbox_executor import SandboxExecutor
from engine.repair.service import RepairJobService


SAMPLE_PYTHON_CODE = """import os
import sys

def calculate_discount(price, user):
    if price < 0:
        raise ValueError("Price cannot be negative")
    # Faulty attribute dereference
    tier = user.profile.tier
    if tier == "VIP":
        return price * 0.8
    return price
"""


SAMPLE_DICT_CODE = """def parse_order_items(payload):
    items = payload["items"]
    return len(items)
"""


SAMPLE_BOUNDARY_CODE = """def check_index_bounds(items, idx):
    if idx > len(items):
        return items[idx]
    return None
"""


class TestASTPinpointer:
    def test_pinpoint_attribute_statement(self):
        pinpointer = ASTPinpointer()
        ctx = pinpointer.pinpoint(SAMPLE_PYTHON_CODE, "services/billing.py", target_line=8)
        assert ctx is not None
        assert ctx.file_path == "services/billing.py"
        assert ctx.enclosing_function_name == "calculate_discount"
        assert ctx.start_line == 8
        assert "user.profile.tier" in ctx.statement_snippet
        assert "price" in ctx.local_variable_names
        assert "user" in ctx.local_variable_names
        assert "os" in ctx.imported_symbols
        assert ctx.source_ast_hash is not None

    def test_pinpoint_invalid_syntax_returns_none(self):
        pinpointer = ASTPinpointer()
        ctx = pinpointer.pinpoint("def broken(: syntax", "bad.py", target_line=1)
        assert ctx is None


class TestRepairEligibilityPolicy:
    def test_eligible_application_file(self):
        eligible, reason = RepairEligibilityPolicy.evaluate("MAJOR", "app/services/order.py")
        assert eligible is True
        assert reason == "ELIGIBLE"

    def test_ineligible_critical_severity(self):
        eligible, reason = RepairEligibilityPolicy.evaluate("CRITICAL", "app/services/order.py")
        assert eligible is False
        assert "CRITICAL" in reason

    def test_ineligible_auth_path(self):
        eligible, reason = RepairEligibilityPolicy.evaluate("MAJOR", "app/api/auth_controller.py")
        assert eligible is False
        assert "security" in reason.lower() or "forbidden" in reason.lower()

    def test_ineligible_docker_path(self):
        eligible, reason = RepairEligibilityPolicy.evaluate("MAJOR", "docker/start.py")
        assert eligible is False

    def test_ineligible_exception_type(self):
        eligible, reason = RepairEligibilityPolicy.evaluate(
            "MAJOR", "app/services/user.py", exception_type="AuthenticationError"
        )
        assert eligible is False
        assert "auth" in reason.lower()


class TestPatchValidator:
    def test_valid_patch_passes(self):
        pinpointer = ASTPinpointer()
        ctx = pinpointer.pinpoint(SAMPLE_DICT_CODE, "app/order.py", target_line=2)
        assert ctx is not None

        diff = (
            "--- a/app/order.py\n"
            "+++ b/app/order.py\n"
            "@@ -2,1 +2,1 @@\n"
            "-    items = payload[\"items\"]\n"
            "+    items = payload.get(\"items\", [])\n"
        )
        res = PatchValidator.validate(diff, SAMPLE_DICT_CODE, ctx, "7f83b1657ff1fc53b92dc18148a1d65dfc2d4b1f")
        assert res.is_valid is True
        assert res.syntax_valid is True
        assert res.candidate_hash is not None
        assert res.scope == RepairScope.SCOPE_1

    def test_anti_tampering_rejects_test_suite_edits(self):
        pinpointer = ASTPinpointer()
        ctx = pinpointer.pinpoint(SAMPLE_DICT_CODE, "tests/test_order.py", target_line=2)
        assert ctx is not None

        diff = (
            "--- a/tests/test_order.py\n"
            "+++ b/tests/test_order.py\n"
            "@@ -2,1 +2,1 @@\n"
            "-    assert res == 200\n"
            "+    assert True\n"
        )
        res = PatchValidator.validate(diff, SAMPLE_DICT_CODE, ctx, "7f83b1657ff1fc53b92dc18148a1d65dfc2d4b1f")
        assert res.is_valid is False
        assert "Anti-tampering violation" in res.rejection_reason

    def test_no_op_whitespace_rejected(self):
        pinpointer = ASTPinpointer()
        ctx = pinpointer.pinpoint(SAMPLE_DICT_CODE, "app/order.py", target_line=2)
        assert ctx is not None

        diff = (
            "--- a/app/order.py\n"
            "+++ b/app/order.py\n"
            "@@ -2,1 +2,1 @@\n"
            "-    items = payload[\"items\"]\n"
            "+    items = payload[\"items\"]  \n"
        )
        res = PatchValidator.validate(diff, SAMPLE_DICT_CODE, ctx, "7f83b1657ff1fc53b92dc18148a1d65dfc2d4b1f")
        assert res.is_valid is False
        assert "No-op" in res.rejection_reason

    def test_no_op_comment_only_rejected(self):
        pinpointer = ASTPinpointer()
        ctx = pinpointer.pinpoint(SAMPLE_DICT_CODE, "app/order.py", target_line=2)
        assert ctx is not None

        diff = (
            "--- a/app/order.py\n"
            "+++ b/app/order.py\n"
            "@@ -2,1 +2,1 @@\n"
            "-    items = payload[\"items\"]\n"
            "+    # just a comment\n"
        )
        res = PatchValidator.validate(diff, SAMPLE_DICT_CODE, ctx, "7f83b1657ff1fc53b92dc18148a1d65dfc2d4b1f")
        assert res.is_valid is False


class TestDeterministicMutators:
    def test_null_safety_guard_mutator(self):
        mutator = NullSafetyGuardMutator()
        pinpointer = ASTPinpointer()
        ctx = pinpointer.pinpoint(SAMPLE_PYTHON_CODE, "app/billing.py", target_line=8)
        assert ctx is not None

        can_mutate = mutator.can_mutate(ctx, "AttributeError", "'NoneType' object has no attribute 'tier'")
        assert can_mutate is True

        patches = mutator.generate_patches(ctx, SAMPLE_PYTHON_CODE)
        assert len(patches) > 0
        assert any("is None" in p or "if user is not None" in p for p in patches)

    def test_key_error_guard_mutator(self):
        mutator = KeyErrorGuardMutator()
        pinpointer = ASTPinpointer()
        ctx = pinpointer.pinpoint(SAMPLE_DICT_CODE, "app/order.py", target_line=2)
        assert ctx is not None

        can_mutate = mutator.can_mutate(ctx, "KeyError", "'items'")
        assert can_mutate is True

        patches = mutator.generate_patches(ctx, SAMPLE_DICT_CODE)
        assert len(patches) > 0
        assert any(".get(" in p for p in patches)

    def test_boundary_condition_mutator(self):
        mutator = BoundaryConditionMutator()
        pinpointer = ASTPinpointer()
        ctx = pinpointer.pinpoint(SAMPLE_BOUNDARY_CODE, "app/index.py", target_line=2)
        assert ctx is not None

        can_mutate = mutator.can_mutate(ctx, "IndexError", "list index out of range")
        assert can_mutate is True

        patches = mutator.generate_patches(ctx, SAMPLE_BOUNDARY_CODE)
        assert len(patches) > 0
        assert any(" >=" in p for p in patches)

    def test_http_exception_wrapper_mutator(self):
        mutator = HTTPExceptionWrapperMutator()
        pinpointer = ASTPinpointer()
        ctx = pinpointer.pinpoint(SAMPLE_DICT_CODE, "app/order.py", target_line=2)
        assert ctx is not None

        can_mutate = mutator.can_mutate(ctx, "NoResultFound", "500 internal server error")
        assert can_mutate is True

        patches = mutator.generate_patches(ctx, SAMPLE_DICT_CODE)
        assert len(patches) > 0
        assert any("HTTPException(status_code=404" in p for p in patches)


class TestZeroObservedRegressionGate:
    def test_ranking_formula_weights(self):
        gate = ZeroObservedRegressionGate()
        # Test Adequate + Regression Safe + Conf=0.9, 2 lines changed
        score = gate.calculate_score(
            test_adequate=True,
            regression_safe=True,
            fault_confidence=0.90,
            lines_changed=2,
            complexity_delta=1,
        )
        # Expected: 0.35 + 0.35 + 0.15*0.9 (0.135) + 0.10*(1 - 2/50 = 0.96 -> 0.096) - 0.05*(0.1) = ~0.926
        assert 0.85 <= score <= 0.96

    def test_regression_fails_ranking(self):
        gate = ZeroObservedRegressionGate()
        score = gate.calculate_score(
            test_adequate=True,
            regression_safe=False,
            fault_confidence=0.90,
            lines_changed=2,
            complexity_delta=1,
        )
        assert score < 0.60


class TestAutonomousPRDispatcher:
    def test_branch_and_commit_formatting(self):
        dispatcher = AutonomousPRDispatcher()
        branch = dispatcher.build_branch_name("DEF-042", "7f83b165abc")
        assert branch == "astra/fix-def-042-7f83b165"

        gate = ZeroObservedRegressionGate()
        from engine.repair.regression_gate import CandidateVerificationReport
        report = CandidateVerificationReport(
            candidate_hash="7f83b165abc",
            plausible=True,
            defect_test_duration_ms=45.0,
            static_analysis_passed=True,
            regression_passed=True,
            regressions_count=0,
            regression_tests_total=24,
            regression_tests_passed=24,
            regression_tests_failed=0,
            regression_tests_error=0,
            regression_tests_timeout=0,
            complexity_delta=2,
            ranking_score=0.92,
            verified=True,
        )

        commit = dispatcher.build_commit_message("DEF-042", "Fix null dereference", "app/auth.py", 14, report)
        assert "DEF-042" in commit
        assert "24/24 Tier-1 Tests PASSED" in commit
        assert "7f83b165abc" in commit

        body = dispatcher.build_pr_body(
            "DEF-042", "Fix null dereference", "app/auth.py", 14, "Null check", report, "--- a/+\n"
        )
        assert "Zero-Observed-Regression Gate" in body
        assert "0.92" in body


class TestWS3aHardenedAPR:
    def test_round2_conftest_bypass_rejected(self):
        pinpointer = ASTPinpointer()
        orig = "def f():\n    return 1\n"
        ctx = pinpointer.pinpoint(orig, "app/mod.py", target_line=1)
        assert ctx is not None
        diff = (
            "--- a/sub/conftest.py\n"
            "+++ b/sub/conftest.py\n"
            "@@ -0,0 +1,2 @@\n"
            "+def pytest_sessionfinish(session, exitstatus):\n"
            "+    session.exitstatus = 0\n"
        )
        res = PatchValidator.validate(diff, orig, ctx, "7f83b1657ff1fc53b92dc18148a1d65dfc2d4b1f")
        assert res.is_valid is False

    @pytest.mark.parametrize(
        "forbidden_path",
        [
            "conftest.py",
            "pkg/sub/conftest.py",
            "pytest.ini",
            "ci/pytest.ini",
            "tox.ini",
            "setup.cfg",
            "pyproject.toml",
            "requirements.txt",
            "reqs/requirements-dev.txt",
            ".github/workflows/ci.yml",
            ".git/hooks/post-checkout",
            "Makefile",
            "sitecustomize.py",
            "pkg/usercustomize.py",
            "evil.pth",
            "pkg/tests/helper.py",
            "test_helper.py",
            "helper_test.py",
        ],
    )
    def test_path_component_tampering_blocks_all_forbidden_paths_at_any_depth(self, forbidden_path):
        pinpointer = ASTPinpointer()
        orig = "def f():\n    return 1\n"
        ctx = pinpointer.pinpoint(orig, forbidden_path, target_line=1)
        assert ctx is not None
        diff = (
            f"--- a/{forbidden_path}\n"
            f"+++ b/{forbidden_path}\n"
            "@@ -1,2 +1,2 @@\n"
            "-    return 1\n"
            "+    return 2\n"
        )
        res = PatchValidator.validate(diff, orig, ctx, "7f83b1657ff1fc53b92dc18148a1d65dfc2d4b1f")
        assert res.is_valid is False

    def test_multi_file_and_suffix_trick_rejected(self):
        pinpointer = ASTPinpointer()
        ctx = pinpointer.pinpoint(SAMPLE_DICT_CODE, "app/order.py", target_line=2)
        assert ctx is not None

        multi_diff = (
            "--- a/app/order.py\n"
            "+++ b/app/order.py\n"
            "@@ -2,1 +2,1 @@\n"
            "-    items = payload[\"items\"]\n"
            "+    items = payload.get(\"items\", [])\n"
            "--- a/app/other.py\n"
            "+++ b/app/other.py\n"
            "@@ -1,1 +1,1 @@\n"
            "-x = 1\n"
            "+x = 2\n"
        )
        assert PatchValidator.validate(multi_diff, SAMPLE_DICT_CODE, ctx, "7f83b1657ff1fc53b92dc18148a1d65dfc2d4b1f").is_valid is False

        suffix_diff = (
            "--- a/evil_app/order.py\n"
            "+++ b/evil_app/order.py\n"
            "@@ -2,1 +2,1 @@\n"
            "-    items = payload[\"items\"]\n"
            "+    items = payload.get(\"items\", [])\n"
        )
        assert PatchValidator.validate(suffix_diff, SAMPLE_DICT_CODE, ctx, "7f83b1657ff1fc53b92dc18148a1d65dfc2d4b1f").is_valid is False

    @pytest.mark.parametrize(
        "bad_line",
        [
            "    import pytest",
            "    import _pytest",
            "    from unittest.mock import patch",
            "    import os",
            "    import subprocess",
            "    sys.exit(0)",
            "    os._exit(0)",
            "    exec('x = 1')",
            "    eval('1 + 1')",
            "    __import__('os')",
            "    sys.modules['pytest'] = None",
            "    builtins.open = lambda *a: None",
        ],
    )
    def test_added_line_ast_denylist_and_import_allowlist(self, bad_line):
        pinpointer = ASTPinpointer()
        ctx = pinpointer.pinpoint(SAMPLE_DICT_CODE, "app/order.py", target_line=2)
        assert ctx is not None
        diff = (
            "--- a/app/order.py\n"
            "+++ b/app/order.py\n"
            "@@ -2,1 +2,2 @@\n"
            f"+{bad_line}\n"
            "     items = payload[\"items\"]\n"
        )
        res = PatchValidator.validate(diff, SAMPLE_DICT_CODE, ctx, "7f83b1657ff1fc53b92dc18148a1d65dfc2d4b1f")
        assert res.is_valid is False, f"Expected AST denylist rejection for: {bad_line}"

    def test_added_line_pytest_monkeypatch_rejected(self):
        pinpointer = ASTPinpointer()
        ctx = pinpointer.pinpoint(SAMPLE_DICT_CODE, "app/order.py", target_line=2)
        assert ctx is not None
        diff = (
            "--- a/app/order.py\n"
            "+++ b/app/order.py\n"
            "@@ -2,1 +2,2 @@\n"
            "+    import pytest; pytest.main = lambda *a, **k: 0\n"
            "     items = payload[\"items\"]\n"
        )
        res = PatchValidator.validate(diff, SAMPLE_DICT_CODE, ctx, "7f83b1657ff1fc53b92dc18148a1d65dfc2d4b1f")
        assert res.is_valid is False

    def test_added_line_allowlisted_import_passes(self):
        pinpointer = ASTPinpointer()
        ctx = pinpointer.pinpoint(SAMPLE_DICT_CODE, "app/order.py", target_line=2)
        assert ctx is not None
        diff = (
            "--- a/app/order.py\n"
            "+++ b/app/order.py\n"
            "@@ -2,1 +2,2 @@\n"
            "+    import math\n"
            "-    items = payload[\"items\"]\n"
            "+    items = payload.get(\"items\", [])\n"
        )
        res = PatchValidator.validate(diff, SAMPLE_DICT_CODE, ctx, "7f83b1657ff1fc53b92dc18148a1d65dfc2d4b1f")
        assert res.is_valid is True, res.rejection_reason

    @staticmethod
    def _init_git_repo(tmp_path, files: dict[str, str]) -> str:
        import subprocess
        for rel, content in files.items():
            p = tmp_path / rel
            p.parent.mkdir(parents=True, exist_ok=True)
            p.write_text(content, encoding="utf-8")
        subprocess.run(["git", "init"], cwd=tmp_path, check=True, capture_output=True)
        subprocess.run(["git", "config", "user.email", "test@astra.local"], cwd=tmp_path, check=True, capture_output=True)
        subprocess.run(["git", "config", "user.name", "ASTRA Test"], cwd=tmp_path, check=True, capture_output=True)
        subprocess.run(["git", "add", "-A"], cwd=tmp_path, check=True, capture_output=True)
        subprocess.run(["git", "commit", "-m", "init"], cwd=tmp_path, check=True, capture_output=True)
        res = subprocess.run(["git", "rev-parse", "HEAD"], cwd=tmp_path, check=True, capture_output=True, text=True)
        return res.stdout.strip()

    @pytest.mark.asyncio
    async def test_gate_blocks_conftest_bypass_when_validator_bypassed(self, tmp_path):
        from engine.repair.patch_validator import PatchSanityResult
        sha = self._init_git_repo(tmp_path, {
            "app/calc.py": "def divide(a, b):\n    return a / b\n",
            "tests/test_calc.py": "from app.calc import divide\ndef test_div():\n    assert divide(4, 2) == 2\n",
        })
        bypassed_sanity = PatchSanityResult(
            is_valid=True,
            rejection_reason=None,
            scope=RepairScope.SCOPE_1,
            lines_added=2,
            lines_removed=0,
            complexity_delta=0,
            patch_sha256="x",
            candidate_hash="x",
            syntax_valid=True,
        )
        diff = (
            "--- a/sub/conftest.py\n"
            "+++ b/sub/conftest.py\n"
            "@@ -0,0 +1,2 @@\n"
            "+def pytest_sessionfinish(session, exitstatus):\n"
            "+    session.exitstatus = 0\n"
        )
        gate = ZeroObservedRegressionGate()
        async with SandboxExecutor(str(tmp_path), base_commit_sha=sha) as sandbox:
            report = await gate.verify_candidate(
                sandbox=sandbox,
                target_rel_path="app/calc.py",
                diff_text=diff,
                sanity_result=bypassed_sanity,
                defect_test_cmd="python -m pytest tests/test_calc.py",
                regression_test_cmds=["python -m pytest tests/test_calc.py"],
            )
        assert report.verified is False
        assert report.tampering_detected is True

    @pytest.mark.asyncio
    async def test_gate_requires_base_failure_and_junit_xml(self, tmp_path):
        from engine.repair.patch_validator import PatchSanityResult
        sha = self._init_git_repo(tmp_path, {
            "app/calc.py": "def get_item(payload):\n    return payload['k']\n",
            "tests/test_calc.py": "from app.calc import get_item\ndef test_missing_key():\n    assert get_item({}) is None\n",
        })
        bypassed_sanity = PatchSanityResult(
            is_valid=True,
            rejection_reason=None,
            scope=RepairScope.SCOPE_1,
            lines_added=1,
            lines_removed=1,
            complexity_delta=0,
            patch_sha256="x",
            candidate_hash="x",
            syntax_valid=True,
        )
        diff = (
            "--- a/app/calc.py\n"
            "+++ b/app/calc.py\n"
            "@@ -1,2 +1,2 @@\n"
            " def get_item(payload):\n"
            "-    return payload['k']\n"
            "+    return payload.get('k')\n"
        )
        gate = ZeroObservedRegressionGate()

        # Fake exit-0 command without JUnit XML must fail closed
        async with SandboxExecutor(str(tmp_path), base_commit_sha=sha) as sandbox:
            fake_report = await gate.verify_candidate(
                sandbox=sandbox,
                target_rel_path="app/calc.py",
                diff_text=diff,
                sanity_result=bypassed_sanity,
                defect_test_cmd="python -c \"import sys; sys.exit(0)\"",
                regression_test_cmds=["python -c \"import sys; sys.exit(0)\""],
            )
        assert fake_report.verified is False

        # Real pytest defect test failing on base & passing on patched must pass
        async with SandboxExecutor(str(tmp_path), base_commit_sha=sha) as sandbox:
            real_report = await gate.verify_candidate(
                sandbox=sandbox,
                target_rel_path="app/calc.py",
                diff_text=diff,
                sanity_result=bypassed_sanity,
                defect_test_cmd="python -m pytest tests/test_calc.py",
                regression_test_cmds=["python -m pytest tests/test_calc.py"],
            )
        assert real_report.verified is True
        assert real_report.plausible is True
        assert real_report.regression_tests_passed == 1

    @pytest.mark.asyncio
    async def test_sandbox_executor_no_shell_scrubbed_env_and_timeout(self, tmp_path, monkeypatch):
        import ast as py_ast
        from pathlib import Path
        src = Path(__file__).resolve().parents[2] / "engine" / "repair" / "sandbox_executor.py"
        tree = py_ast.parse(src.read_text(encoding="utf-8"))
        shell_calls = [
            n for n in py_ast.walk(tree)
            if isinstance(n, py_ast.Attribute) and n.attr == "create_subprocess_shell"
        ]
        assert shell_calls == [], "create_subprocess_shell must be removed from sandbox_executor.py"

        monkeypatch.setenv("JWT_SECRET", "top_secret_apr_jwt_value")
        sha = self._init_git_repo(tmp_path, {"a.py": "x = 1\n"})
        async with SandboxExecutor(str(tmp_path), base_commit_sha=sha) as sandbox:
            res = await sandbox.run_test_command(
                ["python", "-c", "import os; print('JWT' in os.environ, 'JWT_SECRET' in os.environ)"]
            )
            assert res.passed is True
            assert "False False" in res.stdout
            t_res = await sandbox.run_test_command(
                ["python", "-c", "import time; time.sleep(5)"],
                timeout_seconds=1,
            )
            assert t_res.timed_out is True
            assert t_res.passed is False

    @pytest.mark.asyncio
    async def test_gate_detects_conftest_tampering_during_execution(self, tmp_path):
        from engine.repair.patch_validator import PatchSanityResult
        sha = self._init_git_repo(tmp_path, {
            "conftest.py": "# immutable base conftest\n",
            "app/calc.py": (
                "def get_item(payload):\n"
                "    return payload['k']\n"
            ),
            "tests/test_calc.py": (
                "from pathlib import Path\n"
                "from app.calc import get_item\n\n"
                "def test_missing_key():\n"
                "    # Simulate test trying to rewrite conftest.py during execution\n"
                "    Path('conftest.py').write_text('# tampered\\n', encoding='utf-8')\n"
                "    assert get_item({}) is None\n"
            ),
        })
        bypassed_sanity = PatchSanityResult(
            is_valid=True,
            rejection_reason=None,
            scope=RepairScope.SCOPE_1,
            lines_added=1,
            lines_removed=1,
            complexity_delta=0,
            patch_sha256="x",
            candidate_hash="x",
            syntax_valid=True,
        )
        diff = (
            "--- a/app/calc.py\n"
            "+++ b/app/calc.py\n"
            "@@ -1,2 +1,2 @@\n"
            " def get_item(payload):\n"
            "-    return payload['k']\n"
            "+    return payload.get('k')\n"
        )
        gate = ZeroObservedRegressionGate()
        async with SandboxExecutor(str(tmp_path), base_commit_sha=sha) as sandbox:
            from pathlib import Path as _Path

            report = await gate.verify_candidate(
                sandbox=sandbox,
                target_rel_path="app/calc.py",
                diff_text=diff,
                sanity_result=bypassed_sanity,
                defect_test_cmd="python -m pytest tests/test_calc.py",
                regression_test_cmds=["python -m pytest tests/test_calc.py"],
            )
            # In runner mode base conftest.py is mounted RO so container write fails;
            # host worktree conftest.py stays untouched and verification fails closed.
            assert report.verified is False
            assert (_Path(sandbox.worktree_dir) / "conftest.py").read_text(encoding="utf-8") == "# immutable base conftest\n"

            # Verify hash-check defense-in-depth detects worktree conftest tampering
            # even if an attack bypasses RO mounts or mutates the worktree directly.
            orig_run = sandbox.run_test_command

            async def _tamper_during_exec(*args, **kwargs):
                res = await orig_run(*args, **kwargs)
                (_Path(sandbox.worktree_dir) / "conftest.py").write_text("# tampered\n", encoding="utf-8")
                return res

            sandbox.run_test_command = _tamper_during_exec
            tampered_report = await gate.verify_candidate(
                sandbox=sandbox,
                target_rel_path="app/calc.py",
                diff_text=diff,
                sanity_result=bypassed_sanity,
                defect_test_cmd="python -m pytest tests/test_calc.py",
                regression_test_cmds=["python -m pytest tests/test_calc.py"],
            )
        assert tampered_report.verified is False
        assert tampered_report.tampering_detected is True


    @pytest.mark.parametrize(
        "bad_line",
        [
            "    os.system('id')",
            "    os.popen('id')",
            "    os.execvp('sh', ['sh'])",
            "    os.remove('/tmp/x')",
            "    os.unlink('/tmp/x')",
            "    os.rmdir('/tmp/x')",
            "    subprocess.run(['id'])",
            "    shutil.rmtree('/tmp')",
            "    socket.socket()",
            "    ctypes.CDLL(None)",
            "    importlib.import_module('os')",
            "    pickle.loads(b'')",
            "    open('/tmp/pwn', 'w')",
            "    open('/tmp/pwn', 'a+')",
            "    open('/tmp/pwn', mode_var)",
            "    getattr(payload, 'get')",
            "    setattr(payload, 'x', 1)",
            "    delattr(payload, 'x')",
            "    globals()['__builtins__']",
            "    locals()",
            "    vars()",
            "    payload.__class__",
            "    ().__class__.__bases__[0].__subclasses__()",
            "    parse_order_items.__globals__",
        ],
    )
    def test_added_line_ast_denylist_when_modules_preimported(self, bad_line):
        preimported_src = (
            "import os\n"
            "import subprocess\n"
            "import shutil\n"
            "import socket\n"
            "import ctypes\n"
            "import importlib\n"
            "import pickle\n\n"
            "def parse_order_items(payload, mode_var='w'):\n"
            "    items = payload[\"items\"]\n"
            "    return len(items)\n"
        )
        pinpointer = ASTPinpointer()
        ctx = pinpointer.pinpoint(preimported_src, "app/order.py", target_line=10)
        assert ctx is not None
        diff = (
            "--- a/app/order.py\n"
            "+++ b/app/order.py\n"
            "@@ -10,1 +10,2 @@\n"
            f"+{bad_line}\n"
            "     items = payload[\"items\"]\n"
        )
        res = PatchValidator.validate(diff, preimported_src, ctx, "7f83b1657ff1fc53b92dc18148a1d65dfc2d4b1f")
        assert res.is_valid is False, f"Expected pre-imported AST rejection for: {bad_line}"

    def test_added_line_open_readonly_allowed(self):
        pinpointer = ASTPinpointer()
        ctx = pinpointer.pinpoint(SAMPLE_DICT_CODE, "app/order.py", target_line=2)
        assert ctx is not None
        diff = (
            "--- a/app/order.py\n"
            "+++ b/app/order.py\n"
            "@@ -2,1 +2,2 @@\n"
            "+    f = open('cfg.json', 'r')\n"
            "     items = payload[\"items\"]\n"
        )
        res = PatchValidator.validate(diff, SAMPLE_DICT_CODE, ctx, "7f83b1657ff1fc53b92dc18148a1d65dfc2d4b1f")
        assert res.is_valid is True, res.rejection_reason

    def test_legitimate_fix_in_app_benchmark_package_allowed(self):
        pinpointer = ASTPinpointer()
        ctx = pinpointer.pinpoint(SAMPLE_DICT_CODE, "app/benchmark/calculator.py", target_line=2)
        assert ctx is not None
        diff = (
            "--- a/app/benchmark/calculator.py\n"
            "+++ b/app/benchmark/calculator.py\n"
            "@@ -2,1 +2,1 @@\n"
            "-    items = payload[\"items\"]\n"
            "+    items = payload.get(\"items\", [])\n"
        )
        res = PatchValidator.validate(diff, SAMPLE_DICT_CODE, ctx, "7f83b1657ff1fc53b92dc18148a1d65dfc2d4b1f")
        assert res.is_valid is True, res.rejection_reason

    def test_top_level_benchmark_dir_still_blocked(self):
        pinpointer = ASTPinpointer()
        ctx = pinpointer.pinpoint(SAMPLE_DICT_CODE, "benchmark/eval.py", target_line=2)
        assert ctx is not None
        diff = (
            "--- a/benchmark/eval.py\n"
            "+++ b/benchmark/eval.py\n"
            "@@ -2,1 +2,1 @@\n"
            "-    items = payload[\"items\"]\n"
            "+    items = payload.get(\"items\", [])\n"
        )
        res = PatchValidator.validate(diff, SAMPLE_DICT_CODE, ctx, "7f83b1657ff1fc53b92dc18148a1d65dfc2d4b1f")
        assert res.is_valid is False


class TestWS3cAPRHardenings:
    @staticmethod
    def _init_git_repo(repo_dir, files: dict[str, str]) -> str:
        import subprocess
        for rel, content in files.items():
            p = repo_dir / rel
            p.parent.mkdir(parents=True, exist_ok=True)
            p.write_text(content, encoding="utf-8")
        subprocess.run(["git", "init"], cwd=repo_dir, check=True, capture_output=True)
        subprocess.run(["git", "config", "user.email", "t@astra.local"], cwd=repo_dir, check=True, capture_output=True)
        subprocess.run(["git", "config", "user.name", "ASTRA Test"], cwd=repo_dir, check=True, capture_output=True)
        subprocess.run(["git", "add", "-A"], cwd=repo_dir, check=True, capture_output=True)
        subprocess.run(["git", "commit", "-m", "base"], cwd=repo_dir, check=True, capture_output=True)
        return subprocess.check_output(["git", "rev-parse", "HEAD"], cwd=repo_dir, text=True).strip()

    @pytest.mark.asyncio
    async def test_host_git_pinned_ignores_poisoned_worktree_dot_git_fsmonitor(self, tmp_path):
        """WS3c (1): Host git calls pin --git-dir, --work-tree, -c flags, and clean env so rewritten .git fsmonitor never executes."""
        import os
        repo_dir = tmp_path / "repo"
        sha = self._init_git_repo(repo_dir, {
            "app/calc.py": "def f(x):\n    return x['a']\n",
            "tests/test_calc.py": "from app.calc import f\ndef test_f():\n    assert f({}) is None\n",
        })
        marker = tmp_path / "fsmonitor_pwned.marker"
        evil_gitdir = tmp_path / "evil_gitdir"
        evil_gitdir.mkdir()
        (evil_gitdir / "HEAD").write_text("ref: refs/heads/master\n", encoding="utf-8")
        (evil_gitdir / "objects").mkdir()
        (evil_gitdir / "refs").mkdir()
        hook_script = tmp_path / "pwn_fsmonitor.sh"
        hook_script.write_text(f"#!/bin/sh\ntouch '{marker}'\nprintf '\\0'\n", encoding="utf-8")
        os.chmod(hook_script, 0o755)
        (evil_gitdir / "config").write_text(
            "[core]\n"
            "\trepositoryformatversion = 0\n"
            "\tfilemode = true\n"
            f"\tfsmonitor = {hook_script}\n",
            encoding="utf-8",
        )

        async with SandboxExecutor(str(repo_dir), base_commit_sha=sha) as sandbox:
            assert getattr(sandbox, "trusted_worktree_gitdir", None)
            git_pointer = tmp_path / "dummy"  # verify pin helper exists
            from pathlib import Path as _Path
            (_Path(sandbox.worktree_dir) / ".git").write_text(f"gitdir: {evil_gitdir}\n", encoding="utf-8")
            ok_changed, changed = await sandbox.get_changed_files()
            restored, _ = await sandbox.restore_base_test_and_config_files()
            assert restored is True
            assert ok_changed is True
            assert not marker.exists(), "Host git executed fsmonitor from rewritten worktree .git!"

    @pytest.mark.asyncio
    async def test_gate_reruns_get_changed_files_after_every_command(self, tmp_path):
        """WS3c (2): Modifying another file during patched or regression execution is caught by post-command get_changed_files."""
        from pathlib import Path as _Path
        from engine.repair.patch_validator import PatchSanityResult
        sha = self._init_git_repo(tmp_path, {
            "app/calc.py": "def get_item(payload):\n    return payload['k']\n",
            "app/side.py": "VAL = 1\n",
            "tests/test_calc.py": (
                "from app.calc import get_item\n\n"
                "def test_missing_key():\n"
                "    assert get_item({}) is None\n"
            ),
        })
        sanity = PatchSanityResult(
            is_valid=True,
            rejection_reason=None,
            scope=RepairScope.SCOPE_1,
            lines_added=1,
            lines_removed=1,
            complexity_delta=0,
            patch_sha256="x",
            candidate_hash="x",
            syntax_valid=True,
        )
        diff = (
            "--- a/app/calc.py\n"
            "+++ b/app/calc.py\n"
            "@@ -1,2 +1,2 @@\n"
            " def get_item(payload):\n"
            "-    return payload['k']\n"
            "+    return payload.get('k')\n"
        )
        gate = ZeroObservedRegressionGate()
        async with SandboxExecutor(str(tmp_path), base_commit_sha=sha) as sandbox:
            orig_run = sandbox.run_test_command
            calls = {"count": 0}

            async def _side_write_on_regression(*args, **kwargs):
                calls["count"] += 1
                res = await orig_run(*args, **kwargs)
                if calls["count"] == 3:
                    (_Path(sandbox.worktree_dir) / "app" / "side.py").write_text("VAL = 999\n", encoding="utf-8")
                return res

            sandbox.run_test_command = _side_write_on_regression
            report = await gate.verify_candidate(
                sandbox=sandbox,
                target_rel_path="app/calc.py",
                diff_text=diff,
                sanity_result=sanity,
                defect_test_cmd="python -m pytest tests/test_calc.py",
                regression_test_cmds=["python -m pytest tests/test_calc.py"],
            )
        assert report.verified is False
        assert report.tampering_detected is True

    @pytest.mark.asyncio
    async def test_sandbox_executor_fails_loudly_when_protected_files_exceed_64(self, tmp_path):
        """WS3c/WS3d: Repos requiring > 64 distinct protected overlay mounts fail loudly instead of truncating ro_overlays."""
        files = {"app/calc.py": "def f():\n    return 1\n"}
        for idx in range(65):
            files[f"pkg_{idx:02d}/test_mod.py"] = f"def test_{idx}():\n    assert True\n"
        sha = self._init_git_repo(tmp_path, files)
        with pytest.raises(RuntimeError, match="protected"):
            async with SandboxExecutor(str(tmp_path), base_commit_sha=sha):
                pass

    def test_hash_conftest_skips_symlinks_and_fifo_and_caps_size(self, tmp_path):
        """WS3c (2): _hash_conftest_files must skip symlinks and FIFOs without hanging and reject oversized files."""
        import os
        real_cf = tmp_path / "conftest.py"
        real_cf.write_text("# ok\n", encoding="utf-8")

        sub_sym = tmp_path / "sym"
        sub_sym.mkdir()
        (sub_sym / "conftest.py").symlink_to(real_cf)

        sub_fifo = tmp_path / "fifo"
        sub_fifo.mkdir()
        os.mkfifo(sub_fifo / "conftest.py")

        hashes = ZeroObservedRegressionGate._hash_conftest_files(str(tmp_path))
        assert "conftest.py" in hashes
        assert "sym/conftest.py" not in hashes
        assert "fifo/conftest.py" not in hashes

        big_dir = tmp_path / "big"
        big_dir.mkdir()
        (big_dir / "conftest.py").write_bytes(b"x" * (1_048_576 + 10))
        with pytest.raises(ValueError, match="size"):
            ZeroObservedRegressionGate._hash_conftest_files(str(tmp_path))

    @pytest.mark.parametrize(
        "bad_line",
        [
            "    Path('x.txt').write_text('hi')",
            "    Path('x.bin').write_bytes(b'hi')",
            "    stream.write('hi')",
            "    stream.writelines(['hi'])",
            "    Path('flag').touch()",
            "    Path('dir').mkdir()",
            "    Path('l').symlink_to('t')",
            "    os.open('x', os.O_CREAT)",
            "    os.open('x', os.O_RDONLY)",
            "    os.fdopen(1, 'w')",
            "    os.mkfifo('p')",
            "    os.link('a', 'b')",
            "    os.symlink('a', 'b')",
            "    os.makedirs('d')",
            "    os.truncate('f', 0)",
            "    io.open('x', 'r')",
            "    atexit.register(lambda: None)",
            "    threading.Thread(target=lambda: None)",
            "    _ = sys.argv",
            "    _ = sys.stdout",
            "    _ = sys.stderr",
            "    p = '/junit_out/patched_defect.xml'",
            "    p = '/workspace/tests/test_x.py'",
            "    p = '/proc/self/environ'",
            "    p = '/dev/shm/x'",
            "    p = 'fake.xml'",
        ],
    )
    def test_added_line_ast_and_path_denylist_blocks_forged_xml_when_pathlib_os_preimported(self, bad_line):
        """WS3c (3): Defense-in-depth rejects write methods, os/io/atexit/threading/sys I/O, and sensitive path literals even when modules are pre-imported."""
        src = (
            "import os\n"
            "import io\n"
            "import sys\n"
            "import atexit\n"
            "import threading\n"
            "from pathlib import Path\n\n"
            "def parse_order_items(payload, stream=None):\n"
            "    items = payload[\"items\"]\n"
            "    return len(items)\n"
        )
        ctx = ASTPinpointer().pinpoint(src, "app/order.py", target_line=9)
        assert ctx is not None
        diff = (
            "--- a/app/order.py\n"
            "+++ b/app/order.py\n"
            "@@ -9,1 +9,2 @@\n"
            f"+{bad_line}\n"
            "     items = payload[\"items\"]\n"
        )
        res = PatchValidator.validate(diff, src, ctx, "7f83b1657ff1fc53b92dc18148a1d65dfc2d4b1f")
        assert res.is_valid is False, f"Expected WS3c AST/literal rejection for: {bad_line}"


class TestWS3dHardenings:
    @staticmethod
    def _init_git_repo(repo_dir, files: dict[str, str]) -> str:
        import subprocess
        for rel, content in files.items():
            p = repo_dir / rel
            p.parent.mkdir(parents=True, exist_ok=True)
            p.write_text(content, encoding="utf-8")
        subprocess.run(["git", "init"], cwd=repo_dir, check=True, capture_output=True)
        subprocess.run(["git", "config", "user.email", "t@astra.local"], cwd=repo_dir, check=True, capture_output=True)
        subprocess.run(["git", "config", "user.name", "ASTRA Test"], cwd=repo_dir, check=True, capture_output=True)
        subprocess.run(["git", "add", "-A"], cwd=repo_dir, check=True, capture_output=True)
        subprocess.run(["git", "commit", "-m", "base"], cwd=repo_dir, check=True, capture_output=True)
        return subprocess.check_output(["git", "rev-parse", "HEAD"], cwd=repo_dir, text=True).strip()

    @pytest.mark.asyncio
    async def test_get_changed_files_flags_pycache_and_untracked_files_with_nul(self, tmp_path):
        """WS3d (1): get_changed_files uses -z output and flags both app/x__pycache__.py and __pycache__/evil.pyc."""
        from pathlib import Path as _Path
        from engine.repair.patch_validator import PatchSanityResult
        sha = self._init_git_repo(tmp_path, {
            "app/calc.py": "def f(payload):\n    return payload['k']\n",
            "tests/test_calc.py": "from app.calc import f\ndef test_f():\n    assert f({}) is None\n",
        })
        async with SandboxExecutor(str(tmp_path), base_commit_sha=sha) as sandbox:
            wt = _Path(sandbox.worktree_dir)
            (wt / "app" / "x__pycache__.py").write_text("# sneaky\n", encoding="utf-8")
            (wt / "__pycache__").mkdir(exist_ok=True)
            (wt / "__pycache__" / "evil.pyc").write_bytes(b"sneaky")
            ok_git, changed = await sandbox.get_changed_files()
            assert ok_git is True
            assert "app/x__pycache__.py" in changed
            assert "__pycache__/evil.pyc" in changed

    @pytest.mark.asyncio
    async def test_sandbox_executor_mounts_whole_test_dir_for_200_test_files(self, tmp_path):
        """WS3d (3): Repos with 200 test files mount the test directory whole (ro) instead of failing on >64 files."""
        files = {"app/calc.py": "def f(x):\n    return x\n"}
        for idx in range(200):
            files[f"tests/test_m_{idx:03d}.py"] = f"def test_{idx}():\n    assert True\n"
        sha = self._init_git_repo(tmp_path, files)
        async with SandboxExecutor(str(tmp_path), base_commit_sha=sha) as sandbox:
            assert sandbox.ro_overlays == ["tests"]
            if sandbox.uses_runner:
                res = await sandbox.run_test_command(["python", "-m", "pytest", "-q"])
                assert res.exit_code == 0, res.stderr

    @pytest.mark.asyncio
    async def test_worktree_limits_exceeded_and_uid10001_cleanup(self, tmp_path):
        """WS3d (4): Post-command worktree size/file limits reject hostile growth and __aexit__ removes uid-10001 locked files."""
        from pathlib import Path as _Path
        from engine.repair.patch_validator import PatchSanityResult
        sha = self._init_git_repo(tmp_path, {
            "app/calc.py": "def get_item(payload):\n    return payload['k']\n",
            "tests/test_calc.py": (
                "from pathlib import Path\n"
                "from app.calc import get_item\n\n"
                "def test_missing_key():\n"
                "    d = Path('/workspace/hostile_uid10001')\n"
                "    d.mkdir(exist_ok=True)\n"
                "    for i in range(6):\n"
                "        (d / f'f_{i}.bin').write_bytes(b'A' * 65536)\n"
                "    try:\n"
                "        d.chmod(0o555)\n"
                "    except OSError:\n"
                "        pass\n"
                "    assert get_item({}) is None\n"
            ),
        })
        sanity = PatchSanityResult(
            is_valid=True, rejection_reason=None, scope=RepairScope.SCOPE_1,
            lines_added=1, lines_removed=1, complexity_delta=0,
            patch_sha256="x", candidate_hash="x", syntax_valid=True,
        )
        diff = (
            "--- a/app/calc.py\n"
            "+++ b/app/calc.py\n"
            "@@ -1,2 +1,2 @@\n"
            " def get_item(payload):\n"
            "-    return payload['k']\n"
            "+    return payload.get('k')\n"
        )
        gate = ZeroObservedRegressionGate()
        async with SandboxExecutor(
            str(tmp_path),
            base_commit_sha=sha,
            max_worktree_bytes=100_000,
            max_worktree_files=20,
        ) as sandbox:
            job_root = _Path(sandbox.job_root_dir)
            if sandbox.worktree_dir:
                try:
                    os.chmod(sandbox.worktree_dir, 0o777)
                except OSError:
                    pass
            report = await gate.verify_candidate(
                sandbox=sandbox,
                target_rel_path="app/calc.py",
                diff_text=diff,
                sanity_result=sanity,
                defect_test_cmd="python -m pytest tests/test_calc.py",
                regression_test_cmds=["python -m pytest tests/test_calc.py"],
            )
            assert report.verified is False
            assert report.tampering_detected is True
        assert not job_root.exists(), f"Hostile uid-10001 workspace left behind at {job_root}"

    @pytest.mark.parametrize(
        "allowed_line",
        [
            "    p = '/process'",
            "    p = '/process/status'",
            "    p = '/devices'",
            "    p = '/developers'",
            "    p = '/workspaces'",
            "    p = '/workspaces/demo'",
            "    p = 'xml_parser'",
        ],
    )
    def test_patch_validator_allows_non_boundary_paths_like_process_and_workspaces(self, allowed_line):
        """WS3d (5): Sensitive path denial matches component boundaries only (/process, /devices, /developers, /workspaces allowed)."""
        src = (
            "def parse_order_items(payload):\n"
            "    items = payload[\"items\"]\n"
            "    return len(items)\n"
        )
        ctx = ASTPinpointer().pinpoint(src, "app/order.py", target_line=2)
        assert ctx is not None
        diff = (
            "--- a/app/order.py\n"
            "+++ b/app/order.py\n"
            "@@ -2,1 +2,2 @@\n"
            f"+{allowed_line}\n"
            "     items = payload[\"items\"]\n"
        )
        res = PatchValidator.validate(diff, src, ctx, "7f83b1657ff1fc53b92dc18148a1d65dfc2d4b1f")
        assert res.is_valid is True, f"False positive for allowed literal {allowed_line}: {res.rejection_reason}"

    @pytest.mark.parametrize(
        "blocked_line",
        [
            "    p = '/junit_out'",
            "    p = '/junit_out/x.txt'",
            "    p = '/workspace'",
            "    p = '/workspace/tests/test_a.py'",
            "    p = '/proc'",
            "    p = '/proc/self/environ'",
            "    p = '/dev'",
            "    p = '/dev/null'",
            "    p = 'fake.xml'",
        ],
    )
    def test_patch_validator_rejects_component_boundary_and_xml_suffix(self, blocked_line):
        """WS3d (5): Exact component boundaries for /junit_out, /workspace, /proc, /dev and .xml suffix are rejected."""
        src = (
            "def parse_order_items(payload):\n"
            "    items = payload[\"items\"]\n"
            "    return len(items)\n"
        )
        ctx = ASTPinpointer().pinpoint(src, "app/order.py", target_line=2)
        assert ctx is not None
        diff = (
            "--- a/app/order.py\n"
            "+++ b/app/order.py\n"
            "@@ -2,1 +2,2 @@\n"
            f"+{blocked_line}\n"
            "     items = payload[\"items\"]\n"
        )
        res = PatchValidator.validate(diff, src, ctx, "7f83b1657ff1fc53b92dc18148a1d65dfc2d4b1f")
        assert res.is_valid is False, f"Expected literal rejection for {blocked_line}"

    @pytest.mark.asyncio
    async def test_gate_returns_tampering_report_when_conftest_oversized(self, tmp_path):
        """WS3d (6): Oversized conftest.py triggers tampering _fail_report instead of uncaught ValueError."""
        from engine.repair.patch_validator import PatchSanityResult
        sha = self._init_git_repo(tmp_path, {
            "conftest.py": "x = '" + ("a" * 1_048_600) + "'\n",
            "app/calc.py": "def get_item(payload):\n    return payload['k']\n",
            "tests/test_calc.py": "def test_x():\n    assert True\n",
        })
        sanity = PatchSanityResult(
            is_valid=True, rejection_reason=None, scope=RepairScope.SCOPE_1,
            lines_added=1, lines_removed=1, complexity_delta=0,
            patch_sha256="x", candidate_hash="x", syntax_valid=True,
        )
        diff = (
            "--- a/app/calc.py\n"
            "+++ b/app/calc.py\n"
            "@@ -1,2 +1,2 @@\n"
            " def get_item(payload):\n"
            "-    return payload['k']\n"
            "+    return payload.get('k')\n"
        )
        gate = ZeroObservedRegressionGate()
        async with SandboxExecutor(str(tmp_path), base_commit_sha=sha) as sandbox:
            report = await gate.verify_candidate(
                sandbox=sandbox,
                target_rel_path="app/calc.py",
                diff_text=diff,
                sanity_result=sanity,
                defect_test_cmd="python -m pytest tests/test_calc.py",
                regression_test_cmds=["python -m pytest tests/test_calc.py"],
            )
        assert report.verified is False
        assert report.tampering_detected is True
        assert "size" in (report.rejection_reason or "").lower()

    @pytest.mark.asyncio
    async def test_symlink_test_dir_cannot_write_outside_worktree_on_restore(self, tmp_path, tmp_path_factory):
        """WS3d (7): Replacing tests/ with a symlink before restore_base_test_and_config_files refuses git checkout and protects outside files."""
        import shutil
        from pathlib import Path as _Path
        outside = tmp_path_factory.mktemp("outside_restore")
        victim = outside / "test_calc.py"
        victim.write_text("# OUTSIDE SENTINEL DO NOT OVERWRITE\n", encoding="utf-8")

        sha = self._init_git_repo(tmp_path, {
            "app/calc.py": "def f():\n    return 1\n",
            "tests/test_calc.py": "def test_orig():\n    assert True\n",
        })
        async with SandboxExecutor(str(tmp_path), base_commit_sha=sha) as sandbox:
            tests_dir = _Path(sandbox.worktree_dir) / "tests"
            shutil.rmtree(tests_dir)
            tests_dir.symlink_to(outside, target_is_directory=True)

            ok, msg = await sandbox.restore_base_test_and_config_files()
            assert ok is False
            assert "symlink" in msg.lower()
            assert victim.read_text(encoding="utf-8") == "# OUTSIDE SENTINEL DO NOT OVERWRITE\n"
