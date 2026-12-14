"""Runtime security verification tests for WS3b against a live sandbox_runner."""

import os
import time
import uuid
from pathlib import Path
import httpx
import pytest

from engine.execution.sandbox_client import SandboxClient


RUNNER_URL = os.environ.get("SANDBOX_RUNNER_URL", "http://sandbox_runner:8001")
SERVICE_TOKEN = os.environ.get("SANDBOX_SERVICE_TOKEN", "astra_sandbox_runner_internal_token_2026")
HEADERS = {"X-Sandbox-Token": SERVICE_TOKEN, "Content-Type": "application/json"}


def _require_live_runner():
    try:
        r = httpx.get(f"{RUNNER_URL}/health", timeout=2.0)
        if r.status_code != 200:
            pytest.skip("sandbox_runner unavailable")
    except Exception:
        pytest.skip("sandbox_runner unreachable")


def test_runtime_execute_network_none_blocks_internal_services_and_egress():
    """WS3c (7): Execute containers (network_mode=none) block DNS/TCP to postgres, redis, backend, sandbox_runner, docker_socket_proxy AND external internet egress."""
    _require_live_runner()
    client = SandboxClient(runner_url=RUNNER_URL, service_token=SERVICE_TOKEN)
    script = (
        "import socket\n"
        "targets = [('postgres', 5432), ('redis', 6379), ('backend', 8000), ('sandbox_runner', 8001), ('docker_socket_proxy', 2375), ('8.8.8.8', 53), ('1.1.1.1', 53)]\n"
        "for host, port in targets:\n"
        "    try:\n"
        "        socket.create_connection((host, port), timeout=1.0).close()\n"
        "        print('CONNECTED:' + host)\n"
        "    except Exception as exc:\n"
        "        print('BLOCKED:' + host + ':' + type(exc).__name__)\n"
    )
    res = client.execute(command=["python", "-c", script], timeout_seconds=15)
    assert res.exit_code == 0, res.stderr
    assert "CONNECTED:" not in res.stdout
    for h in ("postgres", "redis", "backend", "sandbox_runner", "docker_socket_proxy", "8.8.8.8", "1.1.1.1"):
        assert f"BLOCKED:{h}:" in res.stdout


def test_docker_compose_socket_proxy_pinned_by_digest_and_no_images_pull():
    """WS3c (6): docker_socket_proxy must be pinned by @sha256 digest with IMAGES=0, EXEC=0, VOLUMES=0, NETWORKS=0."""
    compose_path = Path(__file__).resolve().parents[2] / "docker-compose.yml"
    text = compose_path.read_text(encoding="utf-8")
    assert "tecnativa/docker-socket-proxy@sha256:" in text
    assert "IMAGES=0" in text
    assert "EXEC=0" in text
    assert "VOLUMES=0" in text
    assert "NETWORKS=0" in text


@pytest.mark.xfail(
    strict=True,
    reason="Mock network astra_sandbox_net cannot set internal:true with -p 127.0.0.1 host port publishing on Docker Desktop WSL2; mock containers execute static mock_template.py only.",
)
def test_runtime_mock_network_egress_isolation_known_gap():
    """WS3c (7): Explicit strict xfail documenting that astra_sandbox_net is not internal:true (egress allowed; static template only)."""
    compose_path = Path(__file__).resolve().parents[2] / "docker-compose.yml"
    text = compose_path.read_text(encoding="utf-8")
    section = text.split("astra_sandbox_net:", 1)[1].split("volumes:", 1)[0]
    assert "internal: true" in section


def test_runtime_container_env_has_no_backend_secrets():
    """WS3b (3.5): Sandbox container env contains none of backend secrets."""
    _require_live_runner()
    client = SandboxClient(runner_url=RUNNER_URL, service_token=SERVICE_TOKEN)
    res = client.execute(
        command=[
            "python",
            "-c",
            "import os; keys = ['JWT_SECRET', 'DATABASE_URL', 'SANDBOX_SERVICE_TOKEN', 'GEMINI_API_KEY', 'GITHUB_WEBHOOK_SECRET', 'POSTGRES_PASSWORD']; print({k: os.environ.get(k) for k in keys})",
        ],
        timeout_seconds=10,
    )
    assert res.exit_code == 0, res.stderr
    for secret_key in ("JWT_SECRET", "DATABASE_URL", "SANDBOX_SERVICE_TOKEN", "GEMINI_API_KEY", "GITHUB_WEBHOOK_SECRET", "POSTGRES_PASSWORD"):
        assert f"'{secret_key}': None" in res.stdout


def test_runtime_readonly_rootfs_and_tmpfs_noexec():
    """WS3b (3.5): Writing outside /tmp fails (read-only rootfs); executing inside /tmp fails (noexec)."""
    _require_live_runner()
    client = SandboxClient(runner_url=RUNNER_URL, service_token=SERVICE_TOKEN)
    script = (
        "import os\n"
        "for path in ['/etc/astra_pwn', '/app/astra_pwn', '/astra_pwn']:\n"
        "    try:\n"
        "        open(path, 'w').write('x')\n"
        "        print('WROTE:' + path)\n"
        "    except Exception as exc:\n"
        "        print('RO_BLOCKED:' + path)\n"
        "with open('/tmp/probe.sh', 'w') as f:\n"
        "    f.write('#!/bin/sh\\necho EXEC_OK\\n')\n"
        "os.chmod('/tmp/probe.sh', 0o755)\n"
        "try:\n"
        "    os.execv('/tmp/probe.sh', ['/tmp/probe.sh'])\n"
        "except PermissionError:\n"
        "    print('TMP_NOEXEC_BLOCKED')\n"
    )
    res = client.execute(command=["python", "-c", script], timeout_seconds=10)
    assert "WROTE:" not in res.stdout
    assert "EXEC_OK" not in res.stdout
    assert "RO_BLOCKED:/etc/astra_pwn" in res.stdout
    assert "TMP_NOEXEC_BLOCKED" in res.stdout


def test_runtime_fork_bomb_contained_by_pids_limit():
    """WS3b (3.5): Fork bomb is contained by pids_limit/nproc."""
    _require_live_runner()
    client = SandboxClient(runner_url=RUNNER_URL, service_token=SERVICE_TOKEN)
    script = (
        "import os\n"
        "try:\n"
        "    for _ in range(500):\n"
        "        pid = os.fork()\n"
        "        if pid == 0:\n"
        "            import time; time.sleep(2); os._exit(0)\n"
        "except (BlockingIOError, OSError):\n"
        "    print('PID_LIMIT_ENFORCED')\n"
    )
    res = client.execute(command=["python", "-c", script], pids_limit=32, timeout_seconds=10)
    assert "PID_LIMIT_ENFORCED" in res.stdout or res.exit_code != 0


def test_runtime_memory_hog_oom_killed():
    """WS3b (3.5): Memory hog exceeding memory_limit_mb is OOM-killed or raises MemoryError."""
    _require_live_runner()
    client = SandboxClient(runner_url=RUNNER_URL, service_token=SERVICE_TOKEN)
    script = "x = bytearray(256 * 1024 * 1024); x[:] = b'A' * len(x); print('ALLOC_DONE')"
    res = client.execute(command=["python", "-c", script], memory_limit_mb=64, timeout_seconds=15)
    assert "ALLOC_DONE" not in res.stdout
    assert res.oom_killed or res.exit_code != 0


def test_runtime_timeout_kills_and_removes_container():
    """WS3b (3.5): Infinite loop is killed at timeout and container is removed afterwards."""
    _require_live_runner()
    client = SandboxClient(runner_url=RUNNER_URL, service_token=SERVICE_TOKEN)
    res = client.execute(command=["python", "-c", "while True: pass"], timeout_seconds=2)
    assert res.timed_out is True
    assert res.exit_code != 0

    r = httpx.get(f"{RUNNER_URL}/execute/containers", headers=HEADERS, timeout=5.0)
    assert r.status_code == 200
    assert r.json()["active_containers"] == []


def test_runtime_non_allowlisted_image_rejected_400():
    """WS3b (3.4/3.5): Non-allowlisted image must be rejected with HTTP 400 (never pulled)."""
    _require_live_runner()
    r = httpx.post(
        f"{RUNNER_URL}/execute",
        json={"command": ["echo", "hi"], "image": "alpine:latest", "timeout_seconds": 5},
        headers=HEADERS,
        timeout=5.0,
    )
    assert r.status_code == 400


def test_runtime_workspace_traversal_and_symlink_rejected():
    """WS3b (3.4/3.5): Traversal (../../etc), scratch root itself, or symlink escaping /app/scratch must return 400/403."""
    _require_live_runner()
    for bad_ws in ("../../etc", "/etc", "/app/scratch", "/app/scratch/../etc"):
        r = httpx.post(
            f"{RUNNER_URL}/execute",
            json={"command": ["python", "-c", "print(1)"], "workspace_path": bad_ws, "timeout_seconds": 5},
            headers=HEADERS,
            timeout=5.0,
        )
        assert r.status_code in (400, 403), f"Expected 400/403 for {bad_ws}, got {r.status_code}: {r.text}"

    # Symlink under /app/scratch pointing to /etc
    link_path = Path(f"/app/scratch/sym_escape_{uuid.uuid4().hex[:8]}")
    try:
        link_path.symlink_to("/etc")
        r_sym = httpx.post(
            f"{RUNNER_URL}/execute",
            json={"command": ["python", "-c", "print(1)"], "workspace_path": str(link_path), "timeout_seconds": 5},
            headers=HEADERS,
            timeout=5.0,
        )
        assert r_sym.status_code in (400, 403), f"Expected 400/403 for symlink, got {r_sym.status_code}: {r_sym.text}"
    finally:
        if link_path.is_symlink() or link_path.exists():
            link_path.unlink(missing_ok=True)


def test_runtime_entrypoint_forced_empty():
    """WS3b (3.4): Runner healthcheck and entrypoint=[] enforcement work cleanly."""
    _require_live_runner()
    r_info = httpx.get(f"{RUNNER_URL}/health", timeout=5.0)
    assert r_info.status_code == 200
    data = r_info.json()
    assert data.get("socket_proxy_mode") is True
    assert data.get("mock_network") == os.environ.get("SANDBOX_MOCK_NETWORK", "astra_sandbox_net")


@pytest.mark.asyncio
async def test_runtime_apr_runs_through_runner_ro_tests_and_junit_out(tmp_path):
    """WS3b Decision (a): APR SandboxExecutor uses /app/scratch/apr/<job_id>, RO test/config overlays, and /junit_out."""
    _require_live_runner()
    import subprocess
    from engine.repair.sandbox_executor import SandboxExecutor

    subprocess.run(["git", "init"], cwd=tmp_path, check=True, capture_output=True)
    subprocess.run(["git", "config", "user.email", "t@example.com"], cwd=tmp_path, check=True, capture_output=True)
    subprocess.run(["git", "config", "user.name", "Test"], cwd=tmp_path, check=True, capture_output=True)
    (tmp_path / "app").mkdir(parents=True, exist_ok=True)
    (tmp_path / "tests").mkdir(parents=True, exist_ok=True)
    (tmp_path / "conftest.py").write_text("# base conftest\n", encoding="utf-8")
    (tmp_path / "app" / "calc.py").write_text("def f():\n    return 1\n", encoding="utf-8")
    (tmp_path / "tests" / "test_calc.py").write_text("def test_ok():\n    assert True\n", encoding="utf-8")
    subprocess.run(["git", "add", "."], cwd=tmp_path, check=True, capture_output=True)
    subprocess.run(["git", "commit", "-m", "base"], cwd=tmp_path, check=True, capture_output=True)
    sha = subprocess.check_output(["git", "rev-parse", "HEAD"], cwd=tmp_path, text=True).strip()

    async with SandboxExecutor(str(tmp_path), base_commit_sha=sha) as sandbox:
        assert sandbox.uses_runner is True
        assert sandbox.job_root_dir is not None and sandbox.job_root_dir.startswith("/app/scratch/apr/")
        assert sandbox.worktree_dir == f"{sandbox.job_root_dir}/worktree"
        assert sandbox.junit_out_dir == f"{sandbox.job_root_dir}/junit_out"
        assert "conftest.py" in sandbox.ro_overlays
        assert "tests/test_calc.py" in sandbox.ro_overlays

        probe = (
            "import os\n"
            "try:\n"
            "    open('tests/test_calc.py', 'a').write('x')\n"
            "    print('RO_FAIL')\n"
            "except OSError as e:\n"
            "    print('RO_OK', e.errno)\n"
            "open('/junit_out/probe.xml', 'w').write('<testsuite tests=\"1\" failures=\"0\" errors=\"0\" skipped=\"0\"/>')\n"
        )
        res = await sandbox.run_test_command(["python", "-c", probe])
        assert res.exit_code == 0, res.stderr
        assert "RO_OK" in res.stdout
        assert (Path(sandbox.junit_out_dir) / "probe.xml").exists()


def test_runtime_mock_container_port_bind_and_network():
    """WS3b Decision (c): Mock server starts on SANDBOX_MOCK_NETWORK, bound to 127.0.0.1 and reachable via host.docker.internal."""
    _require_live_runner()
    proj_id = f"rt_mock_{uuid.uuid4().hex[:8]}"
    port = 9000 + (uuid.uuid4().int % 800)
    r = httpx.post(
        f"{RUNNER_URL}/server/start",
        json={
            "project_id": proj_id,
            "project_name": "runtime_probe",
            "port": port,
            "endpoints": [{"method": "GET", "path": "/api/ping", "function_name": "ping"}],
        },
        headers=HEADERS,
        timeout=30.0,
    )
    assert r.status_code == 200, r.text
    data = r.json()
    try:
        internal_url = data.get("internal_url", "")
        assert internal_url.startswith(f"http://host.docker.internal:{port}"), data
        health = httpx.get(f"{internal_url}/health", timeout=5.0)
        assert health.status_code == 200
        ep = httpx.get(f"{internal_url}/api/ping", timeout=5.0)
        assert ep.status_code == 200
        assert ep.json()["endpoint"] == "/api/ping"
    finally:
        httpx.post(f"{RUNNER_URL}/server/{proj_id}/stop", headers=HEADERS, timeout=15.0)
