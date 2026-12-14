"""
ASTRA Sandbox Runner Service.
Provides isolated, ephemeral containerized execution of untrusted user/repository code
and manages isolated mock-server containers for project API testing.
Runs on an internal isolated Docker network; communicates with Docker daemon via mounted socket.
"""

import hmac
import json
import logging
import os
import re
import socket
import time
from datetime import datetime, timezone
from typing import Any, Dict, List, Literal, Mapping, Optional
import docker
from docker.errors import DockerException, NotFound, APIError
from fastapi import FastAPI, Header, HTTPException, status, Depends
from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator
import httpx


app = FastAPI(
    title="ASTRA Sandbox Runner",
    version="2.0.0",
    description="Internal isolated execution service for untrusted test, repository, and mock server execution"
)

logger = logging.getLogger("astra.sandbox_runner")

DEFAULT_SERVICE_TOKEN = "astra_sandbox_runner_internal_token_2026"
SERVICE_TOKEN = os.environ.get("SANDBOX_SERVICE_TOKEN", DEFAULT_SERVICE_TOKEN)


def _is_default_or_placeholder_token(token: Optional[str]) -> bool:
    low = (token or "").strip().lower()
    return (
        not low
        or low == DEFAULT_SERVICE_TOKEN
        or "change_in_production" in low
        or "dev_environment" in low
    )


def get_sandbox_startup_warnings(
    env_mapping: Optional[Mapping[str, str]] = None,
    token: Optional[str] = None,
) -> List[str]:
    warnings_list: List[str] = []
    env_map = os.environ if env_mapping is None else env_mapping
    if not (env_map.get("ENVIRONMENT") or "").strip():
        warnings_list.append(
            "SECURITY WARNING: ENVIRONMENT is unset in sandbox_runner; defaulting to 'development'."
        )
    tok = SERVICE_TOKEN if token is None else token
    if _is_default_or_placeholder_token(tok):
        warnings_list.append(
            "SECURITY WARNING: sandbox_runner is using default/placeholder SANDBOX_SERVICE_TOKEN."
        )
    return warnings_list


def validate_service_token_for_env(environment: str, token: Optional[str]) -> None:
    """Refuse to start sandbox_runner with dev defaults in production/staging environments."""
    env = (environment or "development").strip().lower()
    if env in {"development", "dev", "test", "local"}:
        return
    if _is_default_or_placeholder_token(token):
        raise RuntimeError(
            "SANDBOX_SERVICE_TOKEN must be configured with a non-default secret in non-development environments."
        )


validate_service_token_for_env(os.environ.get("ENVIRONMENT", "development"), SERVICE_TOKEN)
for _warn in get_sandbox_startup_warnings():
    logger.warning(_warn)


def verify_service_token(x_sandbox_token: Optional[str] = Header(None, alias="X-Sandbox-Token")):
    if not x_sandbox_token or not hmac.compare_digest(x_sandbox_token, SERVICE_TOKEN):
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Invalid or missing X-Sandbox-Token"
        )


class SandboxExecutionRequest(BaseModel):
    command: List[str] = Field(..., description="Structured argv list, never shell string")
    workspace_path: Optional[str] = Field(None, description="Host workspace directory to mount read-only")
    timeout_seconds: int = Field(30, ge=1, le=120, description="Hard timeout in seconds")
    environment: Optional[Dict[str, str]] = Field(None, description="Container environment variables")
    image: str = Field("python:3.11-slim", description="Base container execution image")
    memory_limit_mb: int = Field(512, ge=64, le=1024, description="Memory limit in megabytes")
    pids_limit: int = Field(128, ge=16, le=256, description="Maximum processes/threads (prevents fork-bombs)")
    cpu_quota: float = Field(1.0, ge=0.1, le=2.0, description="CPU allocation quota")


class SandboxExecutionResponse(BaseModel):
    exit_code: int
    stdout: str
    stderr: str
    duration_ms: float
    timed_out: bool
    oom_killed: bool


_PROJECT_NAME_RE = re.compile(r"^[A-Za-z0-9 _.-]{1,80}$")
_PROJECT_ID_RE = re.compile(r"^[A-Za-z0-9_-]{1,64}$")
_ENDPOINT_PATH_RE = re.compile(r"^/[A-Za-z0-9._~:/?#\[\]@!$&'()*+,;=%{}-]{0,255}$")
_ENDPOINT_FUNC_RE = re.compile(r"^[A-Za-z0-9_.:-]{0,128}$")
_MAX_MOCK_ENDPOINTS = 200
_MAX_MOCK_CONFIG_BYTES = 65536


class MockEndpointSpec(BaseModel):
    model_config = ConfigDict(extra="forbid")

    path: str = Field(..., min_length=1, max_length=256)
    method: Literal["GET", "POST", "PUT", "DELETE", "PATCH", "OPTIONS", "HEAD"]
    function_name: Optional[str] = Field(default=None, max_length=128)
    parameters: List[Dict[str, Any]] = Field(default_factory=list, max_length=50)
    summary: Optional[str] = Field(default=None, max_length=256)
    auth_required: Optional[bool] = False

    @field_validator("method", mode="before")
    @classmethod
    def _normalize_method(cls, value: Any) -> str:
        if not isinstance(value, str):
            raise ValueError("HTTP method must be a string")
        return value.strip().upper()

    @field_validator("path")
    @classmethod
    def _validate_path(cls, value: str) -> str:
        cleaned = (value or "").strip()
        if "\n" in value or "\r" in value or "\x00" in value or not _ENDPOINT_PATH_RE.match(cleaned):
            raise ValueError("Invalid endpoint path")
        return cleaned

    @field_validator("function_name")
    @classmethod
    def _validate_function_name(cls, value: Optional[str]) -> Optional[str]:
        if value is None:
            return None
        cleaned = value.strip()
        if not _ENDPOINT_FUNC_RE.match(cleaned):
            raise ValueError("Invalid endpoint function_name")
        return cleaned

    @field_validator("summary")
    @classmethod
    def _validate_summary(cls, value: Optional[str]) -> Optional[str]:
        if value is None:
            return None
        if "\n" in value or "\r" in value or "\x00" in value:
            raise ValueError("Summary contains control characters")
        return value

    @field_validator("parameters")
    @classmethod
    def _validate_parameters(cls, value: List[Dict[str, Any]]) -> List[Dict[str, Any]]:
        for item in value:
            if len(json.dumps(item, separators=(",", ":"))) > 1024:
                raise ValueError("Endpoint parameter descriptor exceeds 1024 bytes")
        return value


# Mock Server Lifecycle Models
class MockServerStartRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    project_id: str
    endpoints: List[MockEndpointSpec] = Field(default_factory=list, max_length=_MAX_MOCK_ENDPOINTS)
    port: int = Field(..., ge=1, le=65535)
    project_name: Optional[str] = "Project"
    mode: str = "HYBRID"
    timeout_seconds: int = Field(1800, ge=1, le=7200, description="Maximum lifespan before automated cleanup")
    memory_limit_mb: int = Field(512, ge=64, le=1024)
    pids_limit: int = Field(64, ge=16, le=128)
    cpu_quota: float = Field(1.0, ge=0.1, le=2.0)

    @field_validator("project_id")
    @classmethod
    def _validate_project_id(cls, value: str) -> str:
        cleaned = (value or "").strip()
        if not _PROJECT_ID_RE.match(cleaned):
            raise ValueError("Invalid project_id format")
        return cleaned

    @field_validator("project_name")
    @classmethod
    def _validate_project_name(cls, value: Optional[str]) -> str:
        cleaned = (value or "Project").strip()
        if not _PROJECT_NAME_RE.match(cleaned):
            raise ValueError("project_name contains disallowed characters")
        return cleaned

    @model_validator(mode="after")
    def _validate_total_config_size(self) -> "MockServerStartRequest":
        serialized = json.dumps({
            "project_name": self.project_name or "Project",
            "endpoints": [ep.model_dump() for ep in self.endpoints],
            "mode": self.mode,
        }, separators=(",", ":")).encode("utf-8")
        if len(serialized) > _MAX_MOCK_CONFIG_BYTES:
            raise ValueError(f"Mock server configuration exceeds {_MAX_MOCK_CONFIG_BYTES} bytes")
        return self


class MockServerStatusResponse(BaseModel):
    project_id: str
    status: str  # "RUNNING", "STOPPED", "FAILED"
    port: Optional[int] = None
    container_id: Optional[str] = None
    container_name: Optional[str] = None
    base_url: Optional[str] = None
    internal_url: Optional[str] = None
    mode: Optional[str] = None
    started_at: Optional[str] = None
    uptime_seconds: float = 0.0
    error: Optional[str] = None


@app.get("/health")
def health():
    return {"status": "healthy", "service": "astra_sandbox_runner"}


@app.post("/execute", response_model=SandboxExecutionResponse, dependencies=[Depends(verify_service_token)])
def execute_sandbox(payload: SandboxExecutionRequest):
    """
    Spawns an ephemeral, resource-constrained container to execute the provided command.
    Enforces non-root, network isolation, PID limits, memory limits, and hard execution timeouts.
    """
    try:
        client = docker.from_env()
    except DockerException as exc:
        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            detail=f"Docker daemon connection failed: {exc}"
        )

    volumes = {}
    working_dir = "/workspace_work"

    if payload.workspace_path and os.path.exists(payload.workspace_path):
        volumes[payload.workspace_path] = {"bind": "/workspace", "mode": "ro"}
        working_dir = "/workspace"

    container_env = payload.environment.copy() if payload.environment else {}
    container_env["PYTHONUNBUFFERED"] = "1"

    start_time = time.time()
    container = None
    timed_out = False
    oom_killed = False

    try:
        try:
            client.images.get(payload.image)
        except NotFound:
            client.images.pull(payload.image)

        container = client.containers.create(
            image=payload.image,
            command=payload.command,
            network_mode="none",  # Complete network isolation
            mem_limit=f"{payload.memory_limit_mb}m",
            memswap_limit=f"{payload.memory_limit_mb}m",
            nano_cpus=int(payload.cpu_quota * 1_000_000_000),
            pids_limit=payload.pids_limit,
            user="10001:10001",  # Non-root unprivileged execution
            read_only=True,     # Read-only root filesystem
            security_opt=["no-new-privileges:true"],
            cap_drop=["ALL"],
            tmpfs={
                "/tmp": "rw,noexec,nosuid,size=64m",
                "/workspace_work": "rw,size=128m"
            },
            volumes=volumes,
            working_dir=working_dir,
            environment=container_env,
            detach=True
        )

        container.start()

        # Poll status until finished or timeout
        deadline = start_time + payload.timeout_seconds
        while time.time() < deadline:
            container.reload()
            if container.status != "running":
                break
            time.sleep(0.2)
        else:
            # Exceeded timeout: kill container
            timed_out = True
            try:
                container.kill()
            except Exception:
                pass

        container.reload()
        state = container.attrs.get("State", {})
        oom_killed = bool(state.get("OOMKilled", False))
        exit_code = state.get("ExitCode", 124 if timed_out else 1)

        raw_logs = container.logs(stdout=True, stderr=True)
        output_str = raw_logs.decode("utf-8", errors="replace")

        duration_ms = round((time.time() - start_time) * 1000, 2)

        return SandboxExecutionResponse(
            exit_code=exit_code,
            stdout=output_str,
            stderr="[ASTRA CONTAINER TIMEOUT] Execution exceeded maximum allocated time limit." if timed_out else "",
            duration_ms=duration_ms,
            timed_out=timed_out,
            oom_killed=oom_killed
        )

    except Exception as exc:
        duration_ms = round((time.time() - start_time) * 1000, 2)
        return SandboxExecutionResponse(
            exit_code=1,
            stdout="",
            stderr=f"Sandbox runner error: {str(exc)}",
            duration_ms=duration_ms,
            timed_out=False,
            oom_killed=False
        )

    finally:
        if container:
            try:
                container.remove(force=True)
            except Exception:
                pass


# ==============================================================================
# Containerized Mock Server Lifecycle Endpoints (P0.5)
# ==============================================================================

def _resolve_mock_network(client: docker.DockerClient) -> str:
    """Resolve the Docker network this sandbox_runner container belongs to."""
    explicit = os.environ.get("SANDBOX_DOCKER_NETWORK")
    if explicit:
        return explicit
    try:
        self_container = client.containers.get(socket.gethostname())
        nets = list((self_container.attrs.get("NetworkSettings", {}).get("Networks") or {}).keys())
        if nets:
            return nets[0]
    except Exception:
        pass
    return "astra_default"


@app.post("/server/start", response_model=MockServerStatusResponse, dependencies=[Depends(verify_service_token)])
def start_mock_server(payload: MockServerStartRequest):
    """
    Spawns an isolated, non-root, resource-constrained container running the generated mock server.
    Ensures zero host-side execution.
    """
    try:
        client = docker.from_env()
    except DockerException as exc:
        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            detail=f"Docker daemon connection failed: {exc}"
        )

    clean_pid = payload.project_id.replace("-", "_")
    container_name = f"astra_mock_{clean_pid}"

    # 1. Terminate & remove prior container if any
    try:
        old_container = client.containers.get(container_name)
        old_container.stop(timeout=2)
        old_container.remove(force=True)
    except NotFound:
        pass
    except Exception:
        pass

    # 2. Spawn isolated mock server container using baked immutable template
    container = None
    mock_config_json = json.dumps({
        "project_name": payload.project_name or "Project",
        "endpoints": [ep.model_dump() for ep in payload.endpoints],
        "mode": payload.mode,
    })
    try:
        container = client.containers.create(
            image="astra-sandbox_runner:latest",
            command=["python", "/app/mock_template.py", str(payload.port)],
            environment={
                "ASTRA_MOCK_CONFIG": mock_config_json,
                "PYTHONUNBUFFERED": "1",
            },
            name=container_name,
            user="10001:10001",  # Strict non-root execution
            read_only=True,      # Read-only root filesystem
            security_opt=["no-new-privileges:true"],
            cap_drop=["ALL"],    # Drop all kernel capabilities
            tmpfs={"/tmp": "rw,noexec,nosuid,size=64m"},
            mem_limit=f"{payload.memory_limit_mb}m",
            memswap_limit=f"{payload.memory_limit_mb}m",
            pids_limit=payload.pids_limit,
            nano_cpus=int(payload.cpu_quota * 1_000_000_000),
            ports={f"{payload.port}/tcp": ("0.0.0.0", payload.port)},
            network=_resolve_mock_network(client),
            labels={
                "astra.service": "mock_server",
                "astra.project_id": payload.project_id,
                "astra.port": str(payload.port),
                "astra.mode": payload.mode,
                "astra.created_at": str(time.time()),
                "astra.timeout_seconds": str(payload.timeout_seconds),
            },
            detach=True
        )
        container.start()

    except Exception as exc:
        if container:
            try:
                container.remove(force=True)
            except Exception:
                pass
        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            detail=f"Failed to spawn mock server container: {exc}"
        )

    # 3. Wait for readiness probe via container internal network
    ready = False
    start_wait = time.time()
    health_url = f"http://{container_name}:{payload.port}/health"

    while (time.time() - start_wait) < 5.0:
        container.reload()
        if container.status != "running":
            logs = container.logs(stdout=True, stderr=True).decode("utf-8", errors="replace")
            container.remove(force=True)
            raise HTTPException(
                status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
                detail=f"Mock server crashed on startup: {logs[:500]}"
            )
        try:
            with httpx.Client(timeout=0.3) as http_client:
                r = http_client.get(health_url)
                if r.status_code in [200, 204, 301, 302]:
                    ready = True
                    break
        except Exception:
            pass
        time.sleep(0.15)

    if not ready:
        logs = container.logs(stdout=True, stderr=True).decode("utf-8", errors="replace")
        container.remove(force=True)
        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            detail=f"Mock server health check timed out. Logs: {logs[:500]}"
        )

    return MockServerStatusResponse(
        project_id=payload.project_id,
        status="RUNNING",
        port=payload.port,
        container_id=container.id[:12],
        container_name=container_name,
        base_url=f"http://localhost:{payload.port}",
        internal_url=f"http://{container_name}:{payload.port}",
        mode=payload.mode,
        started_at=datetime.now(timezone.utc).isoformat(),
        uptime_seconds=round(time.time() - start_wait, 1)
    )


@app.get("/server/{project_id}/status", response_model=MockServerStatusResponse, dependencies=[Depends(verify_service_token)])
def get_mock_server_status(project_id: str):
    """Inspects running status and health of a project's mock server container."""
    try:
        client = docker.from_env()
    except DockerException as exc:
        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            detail=f"Docker daemon connection failed: {exc}"
        )

    clean_pid = project_id.replace("-", "_")
    container_name = f"astra_mock_{clean_pid}"

    try:
        container = client.containers.get(container_name)
    except NotFound:
        return MockServerStatusResponse(
            project_id=project_id,
            status="STOPPED",
            port=None,
            base_url=None,
            mode=None,
            uptime_seconds=0.0
        )

    container.reload()
    if container.status != "running":
        container.remove(force=True)
        return MockServerStatusResponse(
            project_id=project_id,
            status="STOPPED",
            port=None,
            base_url=None,
            mode=None,
            uptime_seconds=0.0
        )

    labels = container.labels or {}
    created_at = float(labels.get("astra.created_at", time.time()))
    timeout_s = float(labels.get("astra.timeout_seconds", 1800))
    port = int(labels.get("astra.port", 0)) or None
    mode = labels.get("astra.mode", "HYBRID")

    # Check timeout expiration
    if (time.time() - created_at) > timeout_s:
        container.stop(timeout=1)
        container.remove(force=True)
        return MockServerStatusResponse(
            project_id=project_id,
            status="STOPPED",
            port=None,
            base_url=None,
            mode=None,
            uptime_seconds=0.0
        )

    uptime = round(time.time() - created_at, 1)
    started_at_str = datetime.fromtimestamp(created_at, timezone.utc).isoformat()

    return MockServerStatusResponse(
        project_id=project_id,
        status="RUNNING",
        port=port,
        container_id=container.id[:12],
        container_name=container_name,
        base_url=f"http://localhost:{port}" if port else None,
        internal_url=f"http://{container_name}:{port}" if port else None,
        mode=mode,
        started_at=started_at_str,
        uptime_seconds=uptime
    )


@app.post("/server/{project_id}/stop", dependencies=[Depends(verify_service_token)])
def stop_mock_server(project_id: str):
    """Terminates and forcefully destroys the project's mock server container."""
    try:
        client = docker.from_env()
    except DockerException as exc:
        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            detail=f"Docker daemon connection failed: {exc}"
        )

    clean_pid = project_id.replace("-", "_")
    container_name = f"astra_mock_{clean_pid}"
    port = None

    try:
        container = client.containers.get(container_name)
        labels = container.labels or {}
        port = labels.get("astra.port")
        container.stop(timeout=2)
        container.remove(force=True)
    except NotFound:
        return {"status": "STOPPED", "message": "No active sandbox server was running."}
    except Exception as exc:
        return {"status": "STOPPED", "message": f"Error stopping container: {exc}"}

    if port:
        return {"status": "STOPPED", "message": f"Sandbox server on port {port} shut down."}
    return {"status": "STOPPED", "message": "Sandbox server shut down."}


@app.post("/server/cleanup", dependencies=[Depends(verify_service_token)])
def cleanup_mock_servers():
    """Scans for and cleans up dead or expired mock server containers."""
    try:
        client = docker.from_env()
    except DockerException as exc:
        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            detail=f"Docker daemon connection failed: {exc}"
        )

    containers = client.containers.list(all=True, filters={"label": "astra.service=mock_server"})
    cleaned = 0
    now = time.time()

    for c in containers:
        try:
            labels = c.labels or {}
            created_at = float(labels.get("astra.created_at", now))
            timeout_s = float(labels.get("astra.timeout_seconds", 1800))
            is_expired = (now - created_at) > timeout_s
            is_dead = c.status != "running"

            if is_expired or is_dead:
                c.stop(timeout=1)
                c.remove(force=True)
                cleaned += 1
        except Exception:
            pass

    return {"status": "ok", "cleaned_containers": cleaned}


@app.get("/server/allocated-ports", dependencies=[Depends(verify_service_token)])
def get_allocated_ports():
    """Returns a list of host ports currently allocated to running mock server containers."""
    try:
        client = docker.from_env()
    except DockerException as exc:
        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            detail=f"Docker daemon connection failed: {exc}"
        )

    containers = client.containers.list(filters={"label": "astra.service=mock_server"})
    allocated = set()
    for c in containers:
        labels = c.labels or {}
        p = labels.get("astra.port")
        if p and p.isdigit():
            allocated.add(int(p))

    return {"allocated_ports": sorted(list(allocated))}
