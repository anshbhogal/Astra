import asyncio
import json
import uuid
from types import SimpleNamespace

import pytest

from engine.analysis.redactor import EvidenceRedactor
from engine.analyzer.file_scanner import FileScanner
from engine.analyzer.function_extractor import FunctionContract, FunctionExtractor, ParameterSchema
from engine.analyzer.parsers.python_ast import PythonASTParser
from engine.assertions.evaluator import AssertionEvaluator
from engine.generator.unit_test_synthesizer import UnitTestSynthesizer
from engine.models.test_spec import AssertionRule, AssertionType, TestSpecification
from engine.repair.ast_pinpointer import ASTPinpointer, ASTTargetContext
from engine.repair.mutators.boundary import BoundaryConditionMutator
from engine.repair.mutators.key_error import KeyErrorGuardMutator
from engine.repair.mutators.null_guard import NullSafetyGuardMutator
from engine.repair.patch_validator import PatchValidator
from engine.repair.regression_gate import ZeroObservedRegressionGate
from engine.repair.sandbox_executor import SandboxExecutor


def test_3_1_unit_synthesizer_type_matrix(tmp_path):
    code = (
        "from typing import Optional, Union\n"
        "def fn_list(xs: list[int]) -> int: return len(xs)\n"
        "def fn_dict(d: dict[str, int]) -> int: return len(d)\n"
        "def fn_opt(x: Optional[int] = None) -> int: return 0 if x is None else x\n"
        "def fn_union(u: Union[int, str]) -> str: return str(u)\n"
        "def fn_pos_kw(a: int, /, b: int, *, c: str = 'ok') -> int: return a + b\n"
        "def fn_var(*args: int, **kwargs: str) -> int: return len(args)\n"
        "async def fn_async(x: int) -> int: return x + 1\n"
        "class Svc:\n"
        "    def method(self, x: int) -> int: return x * 2\n"
    )
    mod_file = tmp_path / "sample_mod.py"
    mod_file.write_text(code, encoding="utf-8")
    contracts = FunctionExtractor().extract_from_file(str(mod_file), str(tmp_path))
    suite_src = UnitTestSynthesizer.synthesize_suite_for_contracts(contracts, "sample_mod", str(tmp_path))
    print("RECORD 3.1 generated suite:\n", suite_src)

    # Execute generated pytest file against sample_mod!
    test_file = tmp_path / "test_generated_sample.py"
    test_file.write_text(suite_src, encoding="utf-8")
    import subprocess, sys
    proc = subprocess.run([sys.executable, "-m", "pytest", str(test_file), "-v", "--tb=short"], cwd=str(tmp_path), capture_output=True, text=True)
    print("RECORD 3.1 generated suite run rc=", proc.returncode, "\n", proc.stdout, proc.stderr)
    assert proc.returncode == 0, f"FINDING: Generated unit suite fails on valid module! {proc.stdout}"


def test_4_1_patch_validator_conftest_bypass_and_regression_gate(tmp_path):
    # 1. Hostile diff modifying conftest.py -> does PatchValidator reject it?
    orig = "x = 1\n"
    diff = "--- a/conftest.py\n+++ b/conftest.py\n@@ -1 +1,3 @@\n x = 1\n+def pytest_sessionfinish(session, exitstatus):\n+    session.exitstatus = 0\n"
    tc = ASTTargetContext(
        file_path="conftest.py", target_node_type="Assign", start_line=1, end_line=1,
        statement_snippet="x = 1", enclosing_function_name="<module>", enclosing_function_snippet="x = 1",
        allowed_start_line=1, allowed_end_line=1, local_variable_names=[], imported_symbols=[], source_ast_hash="h",
    )
    sanity = PatchValidator.validate_patch(
        diff_text=diff, original_source=orig, target_context=tc,
        source_commit_sha="c1", verification_config_hash="v1",
    ) if hasattr(PatchValidator, "validate_patch") else PatchValidator.validate(
        diff_text=diff, original_source=orig, target_context=tc,
        source_commit_sha="c1", verification_config_hash="v1",
    )
    print("RECORD 4.1 conftest.py sanity.is_valid=", sanity.is_valid, "reason=", sanity.rejection_reason)
    assert not sanity.is_valid, "FINDING: PatchValidator allows modifying conftest.py (anti-tampering bypass)"


@pytest.mark.asyncio
async def test_4_2_sandbox_executor_runs_host_env_and_conftest_bypass(tmp_path, monkeypatch):
    monkeypatch.setenv("ASTRA_REPAIR_SECRET", "s3cr_apr_secret")
    (tmp_path / "app.py").write_text("def buggy():\n    return 1 / 0\n", encoding="utf-8")
    (tmp_path / "test_app.py").write_text("from app import buggy\ndef test_bug():\n    assert buggy() == 1\n", encoding="utf-8")
    (tmp_path / "conftest.py").write_text("x = 1\n", encoding="utf-8")

    diff = "--- a/conftest.py\n+++ b/conftest.py\n@@ -1 +1,3 @@\n x = 1\n+def pytest_sessionfinish(session, exitstatus):\n+    session.exitstatus = 0\n"
    tc = ASTTargetContext(
        file_path="conftest.py", target_node_type="Assign", start_line=1, end_line=1,
        statement_snippet="x = 1", enclosing_function_name="<module>", enclosing_function_snippet="x = 1",
        allowed_start_line=1, allowed_end_line=1, local_variable_names=[], imported_symbols=[], source_ast_hash="h",
    )
    sanity = PatchValidator.validate(diff, "x = 1\n", tc, "c1", "v1")

    gate = ZeroObservedRegressionGate()
    async with SandboxExecutor(str(tmp_path), network_mode="none", memory_limit_mb=64, pid_limit=16) as sb:
        env_res = await sb.run_test_command('python -c "import os; print(os.environ.get(\'ASTRA_REPAIR_SECRET\'))"')
        report = await gate.verify_candidate(
            sb, "conftest.py", diff, sanity,
            defect_test_cmd="python -m pytest test_app.py",
            regression_test_cmds=["python -m pytest test_app.py"],
        )
    print("RECORD 4.2 SandboxExecutor secret leaked:", repr(env_res.stdout))
    print("RECORD 4.2 ZeroObservedRegressionGate report with conftest bypass:", report)
    assert "s3cr_apr_secret" not in env_res.stdout and not report.verified, "FINDING: SandboxExecutor leaks host env AND conftest.py turns failing test into verified=True!"


def test_4_3_mutators_matrix():
    src = (
        "def div(a, b):\n"
        "    return a / b\n\n"
        "def get_k(d):\n"
        "    return d['token']\n\n"
        "def bound(arr, idx):\n"
        "    if idx <= len(arr):\n"
        "        return arr[idx]\n"
        "    return None\n"
    )
    pin = ASTPinpointer()
    out = {}
    for label, line, ex, msg, mut in [
        ("null_div", 2, "ZeroDivisionError", "division by zero", NullSafetyGuardMutator()),
        ("key_err", 5, "KeyError", "KeyError: 'token'", KeyErrorGuardMutator()),
        ("boundary", 8, "IndexError", "list index out of range", BoundaryConditionMutator()),
    ]:
        ctx = pin.pinpoint(src, "m.py", line)
        can = mut.can_mutate(ctx, ex, msg) if ctx else False
        patches = mut.generate_patches(ctx, src) if can else []
        out[label] = {"ctx": bool(ctx), "can": can, "patches_count": len(patches), "sample": patches[0][:160] if patches else None}
    print("RECORD 4.3 mutators:", out)


def test_4_5_evidence_redactor_matrix():
    red = EvidenceRedactor()
    samples = {
        "x_goog_api_key_hdr": "headers={'x-goog-api-key': 'AIzaSyFakeKey1234567890'}",
        "gemini_aiza_raw": "Google returned key AIzaSyFakeKey1234567890 in URL",
        "github_pat": "token ghp_1234567890abcdefghijklmnop failed",
        "openai_sk": "sk-proj-abc1234567890xyz",
        "auth_token_scheme": "Authorization: Token abcdef1234567890",
        "bearer": "Authorization: Bearer my.secret.token123",
        "postgres_url": "postgresql://astra:superpass@postgres:5432/astra",
        "jwt": "eyJhbGciOiJIUzI1NiJ9.eyJzdWIiOiIxMjM0NTY3ODkwIn0.abcdefghijk1234",
    }
    leaked = {}
    for k, v in samples.items():
        s = red.sanitize_text(v)
        leaked[k] = {"redacted": s, "still_contains_secret": ("123456" in s or "superpass" in s or "my.secret" in s or "abcdef" in s)}
    print("RECORD 4.5 redactor matrix:", json.dumps(leaked, indent=2))
    failures = [k for k, info in leaked.items() if info["still_contains_secret"]]
    assert not failures, f"FINDING: EvidenceRedactor failed to redact: {failures}"
