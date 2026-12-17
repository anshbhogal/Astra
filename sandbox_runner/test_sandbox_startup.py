"""Startup configuration hardening tests for sandbox_runner."""

import pytest
try:
    from sandbox_runner.main import get_sandbox_startup_warnings, validate_service_token_for_env
except ImportError:
    from main import get_sandbox_startup_warnings, validate_service_token_for_env


def test_sandbox_runner_rejects_default_token_in_production():
    with pytest.raises(RuntimeError):
        validate_service_token_for_env("production", "astra_sandbox_runner_internal_token_2026")
    with pytest.raises(RuntimeError):
        validate_service_token_for_env("staging", "token_change_in_production_value")
    with pytest.raises(RuntimeError):
        validate_service_token_for_env("production", "")

    # Strong token in production and default token in development both pass
    validate_service_token_for_env("production", "strong_random_prod_sandbox_token_998877")
    validate_service_token_for_env("development", "astra_sandbox_runner_internal_token_2026")


def test_sandbox_runner_startup_warnings():
    warns = get_sandbox_startup_warnings({}, "astra_sandbox_runner_internal_token_2026")
    joined = "\n".join(warns)
    assert "ENVIRONMENT" in joined
    assert "SANDBOX_SERVICE_TOKEN" in joined
    assert get_sandbox_startup_warnings({"ENVIRONMENT": "production"}, "strong_random_prod_sandbox_token_998877") == []


def test_containers_create_kwargs_never_allow_privileged_cap_add_or_host_network(monkeypatch):
    """WS3c (6): containers.create kwargs in /execute and /server/start must never include caller-controlled privileged, cap_add, or arbitrary network_mode."""
    from pathlib import Path
    import docker
    try:
        from sandbox_runner import main as runner_main
    except ImportError:
        import main as runner_main

    captured_calls = []

    class _FakeContainer:
        id = "deadbeef12345678"
        status = "exited"
        attrs = {"State": {"ExitCode": 0, "OOMKilled": False}}

        def start(self):
            if "exec" not in getattr(self, "_kw_name", ""):
                self.status = "running"

        def reload(self):
            pass

        def logs(self, **_kw):
            return b"ok"

        def remove(self, **_kw):
            pass

    class _FakeContainers:
        def get(self, *_a, **_k):
            raise docker.errors.NotFound("none")

        def create(self, **kwargs):
            captured_calls.append(kwargs)
            c = _FakeContainer()
            c._kw_name = kwargs.get("name", "")
            return c

    class _FakeClient:
        containers = _FakeContainers()

    monkeypatch.setattr(docker, "from_env", lambda: _FakeClient())

    class _FakeHttpxClient:
        def __init__(self, **_kw):
            pass

        def __enter__(self):
            return self

        def __exit__(self, *_args):
            return False

        def get(self, *_a, **_k):
            return type("R", (), {"status_code": 200})()

    monkeypatch.setattr(runner_main.httpx, "Client", _FakeHttpxClient)

    resp = runner_main.execute_sandbox(
        runner_main.SandboxExecutionRequest(
            command=["python", "-c", "print(1)"],
            image="python:3.11-slim",
            timeout_seconds=5,
        )
    )
    assert resp.infrastructure_error is False
    runner_main.start_mock_server(
        runner_main.MockServerStartRequest(
            project_id="proj_safe_1",
            port=21234,
            endpoints=[runner_main.MockEndpointSpec(path="/ping", method="GET")],
        )
    )
    assert len(captured_calls) == 2
    exec_kw, mock_kw = captured_calls
    for kw in (exec_kw, mock_kw):
        assert "privileged" not in kw
        assert "cap_add" not in kw
        assert kw["entrypoint"] == []
        assert kw["read_only"] is True
        assert kw["cap_drop"] == ["ALL"]
        assert kw["security_opt"] == ["no-new-privileges:true"]
    assert exec_kw["network_mode"] == "none"
    assert "network_mode" not in mock_kw
    assert mock_kw["network"] == runner_main.SANDBOX_MOCK_NETWORK


def test_execute_containers_route_gated_to_non_production(monkeypatch):
    """WS3c (6): /execute/containers must be disabled (404) when ENVIRONMENT is production."""
    from fastapi.testclient import TestClient
    try:
        from sandbox_runner import main as runner_main
    except ImportError:
        import main as runner_main

    monkeypatch.setenv("ENVIRONMENT", "production")
    tc = TestClient(runner_main.app)
    r = tc.get("/execute/containers", headers={"X-Sandbox-Token": runner_main.SERVICE_TOKEN})
    assert r.status_code == 404


def test_socket_proxy_denies_exec_volumes_networks_and_images_with_403():
    """WS3c (6): Live docker_socket_proxy denies /exec, /volumes, /networks, and /images with 403."""
    import os
    import httpx
    if not os.environ.get("DOCKER_HOST", "").startswith("tcp://docker_socket_proxy:"):
        pytest.skip("Must execute inside sandbox_runner connected to astra_docker_proxy_net")
    base = "http://docker_socket_proxy:2375"
    for method, path in [
        ("POST", "/exec/nonexistent/start"),
        ("GET", "/volumes"),
        ("GET", "/networks"),
        ("GET", "/images/json"),
        ("POST", "/images/create?fromImage=alpine&tag=latest"),
    ]:
        resp = httpx.request(method, f"{base}{path}", timeout=3.0)
        assert resp.status_code == 403, f"Expected 403 for {method} {path}, got {resp.status_code}"


def test_apr_scratch_reaper_removes_entries_older_than_30_minutes(tmp_path, monkeypatch):
    """WS3d (4): Startup reaper deletes /app/scratch/apr/* entries older than 30 minutes while keeping fresh entries."""
    import os
    import time
    try:
        from sandbox_runner import main as runner_main
    except ImportError:
        import main as runner_main

    monkeypatch.setattr(runner_main, "SANDBOX_SCRATCH_ROOT", str(tmp_path))
    apr_dir = tmp_path / "apr"
    old_job = apr_dir / "old_job_123"
    fresh_job = apr_dir / "fresh_job_456"
    old_job.mkdir(parents=True)
    fresh_job.mkdir(parents=True)
    (old_job / "locked.txt").write_text("stale", encoding="utf-8")
    (fresh_job / "active.txt").write_text("fresh", encoding="utf-8")
    stale_ts = time.time() - 1900
    os.utime(old_job, (stale_ts, stale_ts))

    reaped = runner_main._reap_stale_apr_scratch(max_age_seconds=1800)
    assert reaped == 1
    assert not old_job.exists()
    assert fresh_job.exists()


def test_cleanup_apr_scratch_blocks_traversal_absolute_symlinks_and_sibling_access(tmp_path, monkeypatch):
    """WS4b (6): Cleanup endpoint rejects ../, absolute paths, symlink escapes, and never touches sibling job dirs."""
    from fastapi import HTTPException
    from fastapi.testclient import TestClient

    try:
        from sandbox_runner import main as runner_main
    except ImportError:
        import main as runner_main

    scratch = tmp_path / "scratch"
    apr_dir = scratch / "apr"
    apr_dir.mkdir(parents=True)
    outside = tmp_path / "outside_secret"
    outside.mkdir()
    (outside / "keep.txt").write_text("secret", encoding="utf-8")

    sibling = apr_dir / "job_b"
    sibling.mkdir()
    (sibling / "keep.txt").write_text("sibling_data", encoding="utf-8")

    job_a = apr_dir / "job_a"
    job_a.mkdir()
    (job_a / "work.py").write_text("x = 1", encoding="utf-8")

    sym_job = apr_dir / "sym_job"
    sym_job.symlink_to(outside, target_is_directory=True)

    monkeypatch.setattr(runner_main, "SANDBOX_SCRATCH_ROOT", str(scratch))
    tc = TestClient(runner_main.app)
    hdrs = {"X-Sandbox-Token": runner_main.SERVICE_TOKEN}

    # 1. Traversal (../) and absolute paths rejected via HTTP & direct invocation
    for bad_id in ("..", "../job_b", "..%2Fjob_b", "/etc/passwd", "job_a/../../job_b"):
        with pytest.raises(HTTPException) as exc_info:
            runner_main.cleanup_apr_scratch_dir(bad_id)
        assert exc_info.value.status_code == 400
        http_r = tc.post(f"/execute/scratch/{bad_id}/cleanup", headers=hdrs)
        assert http_r.status_code in (400, 404), f"Expected 400/404 for {bad_id}, got {http_r.status_code}"

    # 2. Symlinked job dir unlinks ONLY the symlink; outside target directory untouched
    r_sym = tc.post("/execute/scratch/sym_job/cleanup", headers=hdrs)
    assert r_sym.status_code == 200
    assert not sym_job.exists() and not sym_job.is_symlink()
    assert (outside / "keep.txt").read_text(encoding="utf-8") == "secret"

    # 3. Cleaning job_a removes job_a while leaving sibling job_b completely untouched
    r_a = tc.post("/execute/scratch/job_a/cleanup", headers=hdrs)
    assert r_a.status_code == 200
    assert not job_a.exists()
    assert (sibling / "keep.txt").read_text(encoding="utf-8") == "sibling_data"


def test_rmtree_force_owned_does_not_follow_chmod_or_delete_symlink_target_dir(tmp_path):
    """WS4c (6): _rmtree_force_owned removes symlinks safely without following, chmodding, or deleting target project scratch."""
    import os
    import stat
    try:
        from sandbox_runner import main as runner_main
    except ImportError:
        import main as runner_main

    other_proj = tmp_path / "other_project_scratch"
    other_proj.mkdir()
    secret_file = other_proj / "protected.txt"
    secret_file.write_text("untouched", encoding="utf-8")
    os.chmod(other_proj, 0o555)
    os.chmod(secret_file, 0o444)

    job_dir = tmp_path / "apr" / "job_sym"
    job_dir.mkdir(parents=True)
    (job_dir / "nested").mkdir()
    (job_dir / "nested" / "link_to_other_proj").symlink_to(other_proj, target_is_directory=True)
    (job_dir / "file_link").symlink_to(secret_file)

    try:
        runner_main._rmtree_force_owned(job_dir)
        assert not job_dir.exists()
        assert other_proj.exists()
        assert secret_file.read_text(encoding="utf-8") == "untouched"
        # Verify permissions on other_proj were NOT modified to 0o700
        mode_dir = stat.S_IMODE(other_proj.stat().st_mode)
        assert mode_dir == 0o555, f"Target directory was chmodded to {oct(mode_dir)}"
    finally:
        os.chmod(other_proj, 0o755)
        os.chmod(secret_file, 0o644)


def test_mock_server_rejects_compose_and_out_of_range_ports():
    """WS5b (3): MockServerStartRequest must enforce 20000-29999 and reject compose service ports."""
    from pydantic import ValidationError
    try:
        from sandbox_runner import main as runner_main
    except ImportError:
        import main as runner_main

    for bad_port in (5432, 5433, 6379, 8000, 8001, 3000, 2375, 8123, 19999, 30000):
        with pytest.raises((ValidationError, ValueError)):
            runner_main.MockServerStartRequest(
                project_id="proj_port_test",
                port=bad_port,
                endpoints=[],
            )
    ok = runner_main.MockServerStartRequest(project_id="proj_port_test", port=20500, endpoints=[])
    assert ok.port == 20500


