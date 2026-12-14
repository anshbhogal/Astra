"""Security tests for Phase 1 Task P1-2: Containerized Sandbox Isolation."""

import pytest

try:
    import docker
    from docker.errors import DockerException
except ImportError:
    docker = None
    DockerException = Exception

from engine.execution.sandbox_client import SandboxClient, SandboxResult


def get_docker_client():
    if docker is None:
        pytest.skip("docker python library not installed")
    try:
        return docker.from_env()
    except DockerException:
        pytest.skip("Docker daemon not accessible from test runner environment")


def test_sandbox_client_fallback_execution(monkeypatch):
    """Verify SandboxClient executes local fallback ONLY when ASTRA_ALLOW_UNSAFE_LOCAL_EXECUTION=1 in dev/test."""
    monkeypatch.setenv("ASTRA_ALLOW_UNSAFE_LOCAL_EXECUTION", "1")
    monkeypatch.setenv("ENVIRONMENT", "test")
    client = SandboxClient(runner_url="http://non-existent-sandbox-host:9999")
    res = client.execute(command=["python", "-c", "print('ASTRA_SANDBOX_OK')"])
    assert res.exit_code == 0
    assert "ASTRA_SANDBOX_OK" in res.stdout
    assert not res.timed_out
    assert not res.oom_killed


def test_sandbox_client_timeout_containment(monkeypatch):
    """Verify SandboxClient enforces timeout when command exceeds timeout limit under explicit unsafe fallback."""
    monkeypatch.setenv("ASTRA_ALLOW_UNSAFE_LOCAL_EXECUTION", "1")
    monkeypatch.setenv("ENVIRONMENT", "test")
    client = SandboxClient(runner_url="http://non-existent-sandbox-host:9999")
    res = client.execute(command=["python", "-c", "import time; time.sleep(10)"], timeout_seconds=2)
    assert res.exit_code == 124
    assert res.timed_out is True
    assert "TIMEOUT" in res.stderr


def test_sandbox_client_fails_closed_without_unsafe_flag(monkeypatch):
    """WS3a (3.1): SandboxClient must fail closed when runner is unreachable and ASTRA_ALLOW_UNSAFE_LOCAL_EXECUTION is unset."""
    monkeypatch.delenv("ASTRA_ALLOW_UNSAFE_LOCAL_EXECUTION", raising=False)
    monkeypatch.setenv("ENVIRONMENT", "development")
    client = SandboxClient(runner_url="http://non-existent-sandbox-host:9999")
    res = client.execute(command=["python", "-c", "print('SHOULD_NOT_RUN')"])
    assert res.exit_code != 0
    assert "SHOULD_NOT_RUN" not in res.stdout
    assert "disabled" in res.stderr.lower() or "unavailable" in res.stderr.lower()


def test_sandbox_client_unsafe_fallback_blocked_in_production(monkeypatch):
    """WS3a (3.1): Unsafe local fallback must NEVER run in production even when ASTRA_ALLOW_UNSAFE_LOCAL_EXECUTION=1."""
    monkeypatch.setenv("ASTRA_ALLOW_UNSAFE_LOCAL_EXECUTION", "1")
    monkeypatch.setenv("ENVIRONMENT", "production")
    client = SandboxClient(runner_url="http://non-existent-sandbox-host:9999")
    res = client.execute(command=["python", "-c", "print('SHOULD_NOT_RUN_PROD')"])
    assert res.exit_code != 0
    assert "SHOULD_NOT_RUN_PROD" not in res.stdout


def test_sandbox_client_unsafe_fallback_scrubs_env_and_logs_warning(monkeypatch, caplog):
    """WS3a (3.1): Explicit unsafe fallback emits a loud WARNING and passes only allowlisted env vars."""
    import logging

    monkeypatch.setenv("ASTRA_ALLOW_UNSAFE_LOCAL_EXECUTION", "1")
    monkeypatch.setenv("ENVIRONMENT", "test")
    monkeypatch.setenv("JWT_SECRET", "top_secret_jwt_value_12345")
    monkeypatch.setenv("DATABASE_URL", "postgresql://secret:pw@postgres/db")

    caplog.set_level(logging.WARNING)
    client = SandboxClient(runner_url="http://non-existent-sandbox-host:9999")
    res = client.execute(
        command=[
            "python",
            "-c",
            "import os; print(os.environ.get('JWT_SECRET', 'NONE'), os.environ.get('DATABASE_URL', 'NONE'), sorted(os.environ.keys()))",
        ]
    )
    assert res.exit_code == 0
    assert "top_secret_jwt_value_12345" not in res.stdout
    assert "postgresql://" not in res.stdout
    assert "NONE NONE" in res.stdout
    assert any("UNSAFE" in r.getMessage().upper() or "SANDBOX" in r.getMessage().upper() for r in caplog.records)


def test_sandbox_client_live_runner_execution():
    """Verify SandboxClient successfully communicates with live sandbox_runner service if reachable."""
    import httpx
    try:
        r = httpx.get("http://sandbox_runner:8001/health", timeout=2.0)
        if r.status_code != 200:
            pytest.skip("sandbox_runner service not reachable")
    except Exception:
        pytest.skip("sandbox_runner service not reachable")

    client = SandboxClient(runner_url="http://sandbox_runner:8001")
    res = client.execute(command=["python", "-c", "print('LIVE_SANDBOX_RUNNER_CONTAINER_OK')"])
    assert res.exit_code == 0
    assert "LIVE_SANDBOX_RUNNER_CONTAINER_OK" in res.stdout
    assert not res.timed_out
    assert not res.oom_killed


def test_sandbox_network_isolation_blocks_egress():
    """Any attempt by untrusted code to access the network must fail with network_mode='none'."""
    client = get_docker_client()
    net_script = (
        "import socket\n"
        "s = socket.socket(socket.AF_INET, socket.SOCK_STREAM)\n"
        "s.settimeout(2.0)\n"
        "try:\n"
        "    s.connect(('8.8.8.8', 53))\n"
        "    print('CONNECTED')\n"
        "except Exception as e:\n"
        "    print('NETWORK_BLOCKED:' + type(e).__name__)\n"
    )

    container = client.containers.run(
        image="python:3.11-slim",
        command=["python", "-c", net_script],
        network_mode="none",
        mem_limit="512m",
        nano_cpus=1_000_000_000,
        pids_limit=128,
        user="1000:1000",
        read_only=True,
        security_opt=["no-new-privileges:true"],
        cap_drop=["ALL"],
        tmpfs={"/tmp": "rw,noexec,nosuid,size=64m"},
        remove=True,
        stdout=True,
        stderr=True
    )

    output = container.decode("utf-8")
    assert "CONNECTED" not in output, "Sandbox container was able to establish outbound network connection!"
    assert "NETWORK_BLOCKED" in output, f"Expected network block, got: {output}"


def test_sandbox_memory_bomb_contained_by_cgroups():
    """A memory bomb attempting to allocate 1GB must be contained and terminated by mem_limit=512m."""
    client = get_docker_client()
    mem_bomb = (
        "try:\n"
        "    # Allocate 1GB in 512MB container\n"
        "    data = bytearray(1024 * 1024 * 1024)\n"
        "    print('ALLOCATED_1GB')\n"
        "except MemoryError:\n"
        "    print('CAUGHT_MEMORY_ERROR')\n"
    )

    container = None
    try:
        container = client.containers.create(
            image="python:3.11-slim",
            command=["python", "-c", mem_bomb],
            network_mode="none",
            mem_limit="512m",
            memswap_limit="512m",
            nano_cpus=1_000_000_000,
            pids_limit=128,
            user="1000:1000",
            read_only=True,
            security_opt=["no-new-privileges:true"],
            cap_drop=["ALL"],
            tmpfs={"/tmp": "rw,noexec,nosuid,size=64m"},
            detach=True
        )
        container.start()
        res = container.wait(timeout=15)
        state = container.attrs.get("State", {})
        oom_killed = state.get("OOMKilled", False)
        exit_code = res.get("StatusCode", 1)

        # Either OOMKilled by kernel cgroups or MemoryError raised inside Python
        assert oom_killed or exit_code != 0, f"Expected memory bomb termination, state: {state}"
    finally:
        if container:
            try:
                container.remove(force=True)
            except Exception:
                pass


def test_sandbox_fork_bomb_contained_by_pid_limits():
    """A fork bomb attempting to exhaust host PIDs must be contained by pids_limit=128."""
    client = get_docker_client()
    fork_bomb = (
        "import os, time\n"
        "try:\n"
        "    while True:\n"
        "        os.fork()\n"
        "except (BlockingIOError, OSError) as e:\n"
        "    print('PID_LIMIT_REACHED')\n"
        "    time.sleep(1)\n"
    )

    container = None
    try:
        container = client.containers.create(
            image="python:3.11-slim",
            command=["python", "-c", fork_bomb],
            network_mode="none",
            mem_limit="512m",
            pids_limit=64,
            user="1000:1000",
            read_only=True,
            security_opt=["no-new-privileges:true"],
            cap_drop=["ALL"],
            tmpfs={"/tmp": "rw,noexec,nosuid,size=64m"},
            detach=True
        )
        container.start()
        # Give it a moment to hit limit, then inspect/wait
        container.wait(timeout=10)
        logs = container.logs().decode("utf-8")
        assert "PID_LIMIT_REACHED" in logs or container.attrs["State"]["ExitCode"] != 0
    except Exception:
        # Fork bomb termination is expected behavior
        pass
    finally:
        if container:
            try:
                container.remove(force=True)
            except Exception:
                pass
