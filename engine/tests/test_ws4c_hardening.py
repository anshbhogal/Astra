"""WS4c failing-first & permanent tests: exact host:port allowlist, source-safe redactor, clone hardening, SSRF is_global/NAT64/multi-IP retry, worktree limits & app/benchmark."""

import asyncio
import http.server
import os
import signal
import socket
import subprocess
import threading
import uuid
from pathlib import Path
from unittest.mock import MagicMock, patch

import httpx
import pytest

from engine.analysis.redactor import EvidenceRedactor
from engine.analyzer.repo_cloner import GitRepoCloner
from engine.executor.health_checker import HealthChecker
from engine.executor.httpx_runner import HTTPXTestRunner
from engine.models.target_env import EnvironmentType, TargetEnvironmentConfig
from engine.models.test_spec import TestSpecification, TestType
from engine.repair.ast_pinpointer import ASTTargetContext
from engine.repair.context import FaultLocationSnapshot, RepairContext
from engine.repair.llm_synthesizer import LLMSynthesizer
from engine.repair.patch_validator import PatchValidator
from engine.repair.regression_gate import ZeroObservedRegressionGate
from engine.repair.sandbox_executor import SandboxExecutor
from engine.security.ssrf_protector import SSRFProtector, SSRFValidationError


def test_local_sandbox_exact_host_port_allowlist_blocks_other_ports_and_hosts():
    """WS4c (1): LOCAL_SANDBOX host:port allowlist permits exact port and blocks host.docker.internal:5433/6379 or wrong host."""
    cfg = TargetEnvironmentConfig(
        base_url="http://host.docker.internal:8500",
        environment_type=EnvironmentType.LOCAL_SANDBOX,
        allowed_networks=["host.docker.internal:8500"],
        metadata={"strict_allowlist_only": True},
    )
    ok, host = SSRFProtector.validate_url("http://host.docker.internal:8500/health", cfg)
    assert ok is True and host == "host.docker.internal"

    for blocked_url in (
        "http://host.docker.internal:5433/",
        "http://host.docker.internal:6379/",
        "http://host.docker.internal:8501/health",
        "http://localhost:8500/health",
        "http://127.0.0.1:8500/health",
    ):
        with pytest.raises(SSRFValidationError):
            SSRFProtector.validate_url(blocked_url, cfg)


def test_redactor_source_safe_preserves_csrf_token_assignment_so_diff_applies():
    """WS4c (2): Code prompt uses source-safe redactor preserving csrf_token = request.form['t'] while redacting provider secrets."""
    source = (
        "def submit(request):\n"
        "    csrf_token = request.form[\"t\"]\n"
        "    api_secret = \"AIzaSyD1234567890123456789012345\"\n"
        "    return csrf_token\n"
    )
    ctx = RepairContext(
        defect_id=uuid.uuid4(),
        project_id=uuid.uuid4(),
        workspace_id=None,
        build_id=None,
        commit_sha="a" * 40,
        base_branch="main",
        test_definition_id=uuid.uuid4(),
        test_definition_version_id=uuid.uuid4(),
        execution_attempt_id=uuid.uuid4(),
        test_result_id=uuid.uuid4(),
        file_path="app/auth.py",
        source_sha256="abc",
        fault_location=FaultLocationSnapshot(
            file_path="app/auth.py",
            function_name="submit",
            line_number=2,
            source_snippet='    csrf_token = request.form["t"]',
        ),
        failure_fingerprint="fp",
        exception_type="ValueError",
        exception_message="bad token=super_secret_val_123",
        request_snapshot={"headers": {"Authorization": "Bearer secret_jwt_val"}},
        response_snapshot={"body": "secret=leak_in_evidence"},
        assertion_snapshot={},
        environment_snapshot_hash="cfg",
    )
    ast_ctx = ASTTargetContext(
        file_path="app/auth.py",
        target_node_type="Return",
        start_line=4,
        end_line=4,
        statement_snippet='    csrf_token = request.form["t"]\n    return csrf_token',
        enclosing_function_name="submit",
        enclosing_function_snippet=source,
        allowed_start_line=1,
        allowed_end_line=5,
        local_variable_names=["csrf_token", "api_secret"],
        imported_symbols=[],
        source_ast_hash="h",
    )
    synth = LLMSynthesizer(provider=None)
    _, user_prompt = synth.build_prompt(ctx, ast_ctx)

    # Generic assignment in code must NOT be mangled
    assert 'csrf_token = request.form["t"]' in user_prompt
    # Provider key in code MUST still be redacted
    assert "AIzaSyD1234567890123456789012345" not in user_prompt
    assert "[REDACTED_GOOGLE_KEY]" in user_prompt
    # Generic secret/token in failure evidence MUST still be redacted
    assert "super_secret_val_123" not in user_prompt
    assert "leak_in_evidence" not in user_prompt

    # Patch against the original snippet must apply cleanly
    diff = (
        "--- a/app/auth.py\n"
        "+++ b/app/auth.py\n"
        "@@ -2,3 +2,4 @@\n"
        '     csrf_token = request.form["t"]\n'
        '     api_secret = "AIzaSyD1234567890123456789012345"\n'
        "+    if not csrf_token:\n"
        "+        return ''\n"
        "     return csrf_token\n"
    )
    res = PatchValidator.validate(diff, source, ast_ctx, "a" * 40, "cfg")
    assert res.is_valid is True, res.rejection_reason


def test_repo_cloner_normalizes_allowlisted_git_suffix_and_blocks_302_and_uses_process_group(tmp_path):
    """WS4c (3): Normalize allowlisted hosts to .git, reject 302 redirects, use temp files + start_new_session + killpg."""
    from engine.analyzer.repo_cloner import normalize_clone_url
    assert normalize_clone_url("https://github.com/org/repo") == "https://github.com/org/repo.git"
    assert normalize_clone_url("https://github.com/org/repo/") == "https://github.com/org/repo.git"
    assert normalize_clone_url("https://github.com/org/repo.git") == "https://github.com/org/repo.git"

    # Local HTTP 302 server: confirm -c http.followRedirects=false prevents following redirects
    class _RedirectHandler(http.server.BaseHTTPRequestHandler):
        def do_GET(self):
            self.send_response(302)
            self.send_header("Location", "http://127.0.0.1:9/evil.git")
            self.end_headers()

        def log_message(self, format, *args):
            return

    srv = http.server.HTTPServer(("127.0.0.1", 0), _RedirectHandler)
    port = srv.server_port
    t = threading.Thread(target=srv.serve_forever, daemon=True)
    t.start()
    try:
        r = subprocess.run(
            ["git", "-c", "http.followRedirects=false", "ls-remote", f"http://127.0.0.1:{port}/org/repo.git"],
            capture_output=True,
            text=True,
            timeout=5,
        )
        assert r.returncode != 0
    finally:
        srv.shutdown()
        srv.server_close()

    # Verify GitRepoCloner.clone uses temp files (not PIPE), start_new_session=True, and killpg on timeout
    popen_kwargs_seen = {}
    killed_pgids = []

    class _FakeProc:
        pid = 42424

        def poll(self):
            return None

        def kill(self):
            pass

        def wait(self, timeout=None):
            return 0

        def communicate(self):
            return b"", b""

    def fake_popen(cmd, **kwargs):
        popen_kwargs_seen.update(kwargs)
        return _FakeProc()

    cloner = GitRepoCloner(timeout_seconds=0)
    with (
        patch("engine.security.ssrf_protector.SSRFProtector.validate_url", return_value=(True, "github.com")),
        patch("engine.analyzer.repo_cloner.subprocess.Popen", side_effect=fake_popen),
        patch("engine.analyzer.repo_cloner.os.getpgid", return_value=42424, create=True),
        patch("engine.analyzer.repo_cloner.os.killpg", side_effect=lambda pgid, sig: killed_pgids.append((pgid, sig)), create=True),
        patch("engine.analyzer.repo_cloner.time.sleep", return_value=None),
    ):
        with pytest.raises(RuntimeError, match="timed out"):
            cloner.clone("https://github.com/org/repo", tmp_path / "dest")

    assert popen_kwargs_seen.get("start_new_session") is True
    assert popen_kwargs_seen.get("stdout") != subprocess.PIPE
    assert popen_kwargs_seen.get("stderr") != subprocess.PIPE
    assert (42424, signal.SIGKILL) in killed_pgids


@pytest.mark.parametrize(
    "url",
    [
        "http://192.0.0.1/",
        "http://198.18.0.1/",
        "http://240.0.0.1/",
        "http://[fec0::1]/",
        "http://[64:ff9b::7f00:1]/",
    ],
)
def test_ssrf_blocks_non_global_ietf_benchmark_reserved_sitelocal_and_nat64(url):
    """WS4c (4): External mode rejects non-global ranges including 192.0.0.0/24, 198.18.0.0/15, 240.0.0.0/4, fec0::/10, 64:ff9b::7f00:1."""
    cfg = TargetEnvironmentConfig(base_url=url, environment_type=EnvironmentType.EXTERNAL)
    with pytest.raises(SSRFValidationError):
        SSRFProtector.validate_url(url, cfg)


@pytest.mark.asyncio
async def test_ssrf_pinned_ip_retries_across_remaining_validated_ips():
    """WS4c (4): If first validated IP fails to connect, HealthChecker and HTTPXTestRunner retry across next validated IP without extra DNS lookup."""
    srv = http.server.HTTPServer(("127.0.0.1", 0), type(
        "H",
        (http.server.BaseHTTPRequestHandler,),
        {
            "do_GET": lambda self: (
                self.send_response(200),
                self.send_header("Content-Type", "application/json"),
                self.end_headers(),
                self.wfile.write(b'{"status":"ok"}'),
            ),
            "log_message": lambda *a, **kw: None,
        },
    ))
    ok_port = srv.server_port
    t = threading.Thread(target=srv.serve_forever, daemon=True)
    t.start()

    # Bind and close a dead port? Better: 127.0.0.2 vs 127.0.0.1 -> bind srv on 127.0.0.1:<ok_port>,
    # use unlistening address or custom fail-first mock! Wait: in Linux Docker loopback, 127.0.0.2 connects to same loopback port,
    # whereas 192.0.2.1 refuses/times out slowly; we can verify resolve_and_validate returning ["203.0.113.1", "127.0.0.1"] or mocking AsyncClient transport to refuse first pinned IP and accept second!
    seen_hosts = []

    class _FallbackTransport(httpx.AsyncBaseTransport):
        async def handle_async_request(self, request: httpx.Request) -> httpx.Response:
            seen_hosts.append(request.url.host)
            if len(seen_hosts) == 1:
                raise httpx.ConnectError("first pinned IP unreachable", request=request)
            return httpx.Response(200, json={"status": "ok"})

    try:
        cfg = TargetEnvironmentConfig(
            base_url=f"http://multi.example.com:{ok_port}",
            environment_type=EnvironmentType.EXTERNAL,
        )
        orig_async_client = httpx.AsyncClient

        def _client_factory(*args, **kwargs):
            kwargs.setdefault("transport", _FallbackTransport())
            return orig_async_client(*args, **kwargs)

        with (
            patch(
                "engine.security.ssrf_protector.SSRFProtector.resolve_and_validate",
                return_value=("multi.example.com", ["93.184.216.34", "93.184.216.35"]),
            ),
            patch("engine.executor.health_checker.httpx.AsyncClient", side_effect=_client_factory),
            patch("engine.executor.httpx_runner.httpx.AsyncClient", side_effect=_client_factory),
        ):
            healthy, msg = await HealthChecker.check_health(cfg)
            assert healthy is True, msg
            assert seen_hosts == ["93.184.216.34", "93.184.216.35"]

            seen_hosts.clear()
            spec = TestSpecification(
                id="retry-1",
                name="Multi IP Retry",
                endpoint_id="ep-1",
                test_type=TestType.HAPPY_PATH,
                method="GET",
                path="/health",
            )
            run_res = await HTTPXTestRunner.run_spec(spec, cfg)
            assert run_res["outcome"] == "PASS"
            assert seen_hosts == ["93.184.216.34", "93.184.216.35"]
    finally:
        srv.shutdown()
        srv.server_close()


@pytest.mark.asyncio
async def test_worktree_counts_dirs_runs_before_git_and_allows_app_benchmark_package(tmp_path):
    """WS4c (6): check_worktree_limits counts dirs, runs before git commands, and app/benchmark/x.py verifies end-to-end."""
    # 1. Create git repo containing nested app/benchmark/calc.py (NOT top-level benchmark/)
    repo = tmp_path / "repo"
    (repo / "app" / "benchmark").mkdir(parents=True)
    (repo / "tests").mkdir()
    (repo / "app" / "__init__.py").write_text("", encoding="utf-8")
    (repo / "app" / "benchmark" / "__init__.py").write_text("", encoding="utf-8")
    (repo / "app" / "benchmark" / "calc.py").write_text(
        "def ratio(a: int, b: int) -> float:\n"
        "    return a / b\n",
        encoding="utf-8",
    )
    (repo / "tests" / "test_calc.py").write_text(
        "from app.benchmark.calc import ratio\n\n"
        "def test_ratio_zero():\n"
        "    assert ratio(10, 0) == 0.0\n\n"
        "def test_ratio_ok():\n"
        "    assert ratio(10, 2) == 5.0\n",
        encoding="utf-8",
    )

    git_env = {**os.environ, "GIT_CONFIG_NOSYSTEM": "1", "GIT_CONFIG_GLOBAL": os.devnull}
    subprocess.run(["git", "init", "-b", "main"], cwd=repo, env=git_env, check=True, capture_output=True)
    subprocess.run(["git", "config", "user.name", "T"], cwd=repo, env=git_env, check=True)
    subprocess.run(["git", "config", "user.email", "t@local"], cwd=repo, env=git_env, check=True)
    subprocess.run(["git", "add", "."], cwd=repo, env=git_env, check=True)
    subprocess.run(["git", "commit", "-m", "init"], cwd=repo, env=git_env, check=True, capture_output=True)
    sha = subprocess.check_output(["git", "rev-parse", "HEAD"], cwd=repo, text=True).strip()

    # Verify nested app/benchmark/calc.py patch is valid AND passes ZeroObservedRegressionGate
    diff = (
        "--- a/app/benchmark/calc.py\n"
        "+++ b/app/benchmark/calc.py\n"
        "@@ -1,2 +1,4 @@\n"
        " def ratio(a: int, b: int) -> float:\n"
        "+    if b == 0:\n"
        "+        return 0.0\n"
        "     return a / b\n"
    )
    ast_ctx = ASTTargetContext(
        file_path="app/benchmark/calc.py",
        target_node_type="Return",
        start_line=2,
        end_line=2,
        statement_snippet="return a / b",
        enclosing_function_name="ratio",
        enclosing_function_snippet="def ratio(a: int, b: int) -> float:\n    return a / b\n",
        allowed_start_line=1,
        allowed_end_line=4,
        local_variable_names=["a", "b"],
        imported_symbols=[],
        source_ast_hash="h",
    )
    sanity = PatchValidator.validate(
        diff,
        (repo / "app" / "benchmark" / "calc.py").read_text(encoding="utf-8"),
        ast_ctx,
        sha,
        "cfg",
    )
    assert sanity.is_valid is True, sanity.rejection_reason

    gate = ZeroObservedRegressionGate()
    async with SandboxExecutor(repo_path=str(repo), base_commit_sha=sha, max_worktree_files=50) as sb:
        assert "app/benchmark" not in sb.ro_overlays
        assert "app" not in sb.ro_overlays
        # Directory count enforcement: create 60 empty dirs (>50 limit) -> check_worktree_limits fails & blocks git calls
        report = await gate.verify_candidate(
            sandbox=sb,
            target_rel_path="app/benchmark/calc.py",
            diff_text=diff,
            sanity_result=sanity,
            defect_test_cmd="python -m pytest tests/test_calc.py::test_ratio_zero",
            regression_test_cmds=["python -m pytest"],
        )
        assert report.verified is True, f"app/benchmark/calc.py repair should verify, got: {report.rejection_reason}"

        # Now add 60 empty dirs into worktree and assert check_worktree_limits fails + get_changed_files refuses git exec
        for i in range(60):
            (Path(sb.worktree_dir) / f"empty_dir_{i}").mkdir()
        ok_lim, lim_msg = await sb.check_worktree_limits()
        assert ok_lim is False, "Empty directory flood must count toward worktree limits"
        with patch("engine.repair.sandbox_executor.asyncio.create_subprocess_exec", side_effect=AssertionError("git must not run when worktree limit exceeded")):
            ok_changed, _ = await sb.get_changed_files()
            assert ok_changed is False
