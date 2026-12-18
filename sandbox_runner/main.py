"""
ASTRA Sandbox Runner Service.
Provides isolated, ephemeral containerized execution of untrusted user/repository code
and manages isolated mock-server containers for project API testing.
Runs on an internal isolated Docker network; communicates with Docker daemon via mounted socket.
"""

from contextlib import asynccontextmanager
import hmac
import json
import logging
import os
from pathlib import Path, PurePosixPath, PureWindowsPath
import re
import socket
import time
import uuid
from datetime import datetime, timezone
from typing import Any, Dict, List, Literal, Mapping, Optional, Tuple
import docker
from docker.errors import DockerException, ImageNotFound, NotFound, APIError
from docker.types import Ulimit
from fastapi import FastAPI, Header, HTTPException, status, Depends
from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator
import httpx


logger = logging.getLogger("astra.sandbox_runner")

ALLOWED_IMAGES = {
    img.strip()
    for img in os.environ.get("ALLOWED_IMAGES", "python:3.11-slim,astra-sandbox_runner:latest").split(",")
    if img.strip()
}
SANDBOX_SCRATCH_ROOT = os.path.realpath(os.environ.get("SANDBOX_SCRATCH_ROOT", "/app/scratch"))
SANDBOX_MOCK_NETWORK = os.environ.get("SANDBOX_MOCK_NETWORK", "astra_sandbox_net").strip()
SANDBOX_MOCK_BIND_HOST = os.environ.get("SANDBOX_MOCK_BIND_HOST", "127.0.0.1").strip()
_HOST_SCRATCH_ROOT_CACHE: Optional[str] = None


def _rmtree_force_owned(target: Path) -> None:
    """Safely remove an APR scratch subtree containing uid-10001 read-only files without following symlinks."""
    if not target.exists() and not target.is_symlink():
        return
    if target.is_symlink():
        target.unlink(missing_ok=True)
        return
    for cur_root, dirs, files in os.walk(target, topdown=False, followlinks=False):
        cur_p = Path(cur_root)
        try:
            os.chmod(cur_p, 0o700)
        except OSError:
            pass
        for fn in files:
            fp = cur_p / fn
            try:
                if not fp.is_symlink():
                    os.chmod(fp, 0o600)
                fp.unlink(missing_ok=True)
            except OSError:
                pass
        for dn in dirs:
            dp = cur_p / dn
            try:
                if dp.is_symlink():
                    dp.unlink(missing_ok=True)
                else:
                    os.chmod(dp, 0o700)
                    dp.rmdir()
            except OSError:
                pass
    try:
        os.chmod(target, 0o700)
        target.rmdir()
    except OSError:
        pass


def _reap_stale_apr_scratch(max_age_seconds: int = 1800) -> int:
    """Startup/maintenance reaper deleting /app/scratch/apr/* entries older than 30 minutes."""
    apr_root = Path(SANDBOX_SCRATCH_ROOT) / "apr"
    if not apr_root.is_dir() or apr_root.is_symlink():
        return 0
    reaped = 0
    now = time.time()
    for entry in list(apr_root.iterdir()):
        try:
            st = entry.lstat()
            if (now - st.st_mtime) > max_age_seconds:
                _rmtree_force_owned(entry)
                reaped += 1
        except OSError:
            pass
    return reaped


def _sweep_orphaned_containers() -> int:
    """Remove orphaned sandbox execution containers, dead/expired mock servers, and stale APR scratch."""
    cleaned = 0
    cleaned += _reap_stale_apr_scratch()
    try:
        client = docker.from_env()
        exec_orphans = client.containers.list(all=True, filters={"label": "astra.service=sandbox_exec"})
        for c in exec_orphans:
            try:
                c.remove(force=True)
                cleaned += 1
            except Exception:
                pass

        mock_containers = client.containers.list(all=True, filters={"label": "astra.service=mock_server"})
        now = time.time()
        for c in mock_containers:
            try:
                labels = c.labels or {}
                created_at = float(labels.get("astra.created_at", now))
                timeout_s = float(labels.get("astra.timeout_seconds", 1800))
                if c.status != "running" or (now - created_at) > timeout_s:
                    c.stop(timeout=1)
                    c.remove(force=True)
                    cleaned += 1
            except Exception:
                pass
    except Exception as exc:
        logger.warning("Orphan container sweep skipped: %s", exc)
    return cleaned


@asynccontextmanager
async def _lifespan(_app: FastAPI):
    _sweep_orphaned_containers()
    yield
    _sweep_orphaned_containers()


app = FastAPI(
    title="ASTRA Sandbox Runner",
    version="2.0.0",
    description="Internal isolated execution service for untrusted test, repository, and mock server execution",
    lifespan=_lifespan,
)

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
    model_config = ConfigDict(extra="forbid")

    command: List[str] = Field(..., min_length=1, max_length=64, description="Structured argv list, never shell string")
    workspace_path: Optional[str] = Field(None, description="Scratch workspace directory strictly under /app/scratch")
    workspace_writable: bool = Field(False, description="Mount workspace_path read-write (used only for isolated APR worktrees)")
    overlay_root: Optional[str] = Field(None, description="Scratch base-test snapshot directory strictly under /app/scratch")
    ro_overlays: List[str] = Field(default_factory=list, max_length=64, description="Relative paths under overlay_root to mount RO into /workspace")
    output_path: Optional[str] = Field(None, description="Scratch directory strictly under /app/scratch mounted RW at /junit_out")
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
    infrastructure_error: bool = False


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


_MOCK_PORT_MIN = int(os.environ.get("SANDBOX_MOCK_PORT_MIN", "20000"))
_MOCK_PORT_MAX = int(os.environ.get("SANDBOX_MOCK_PORT_MAX", "29999"))
_COMPOSE_PUBLISHED_PORTS = frozenset({5432, 5433, 6379, 8000, 8001, 3000, 2375})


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

    @field_validator("port")
    @classmethod
    def _validate_port_range(cls, value: int) -> int:
        if value in _COMPOSE_PUBLISHED_PORTS:
            raise ValueError(f"Port {value} is reserved for docker-compose services")
        if value < _MOCK_PORT_MIN or value > _MOCK_PORT_MAX:
            raise ValueError(f"Mock-server port {value} must be within {_MOCK_PORT_MIN}-{_MOCK_PORT_MAX}")
        return value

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


def _get_host_scratch_root(client: docker.DockerClient) -> str:
    """Resolve host bind source corresponding to /app/scratch for Docker-out-of-Docker mounts."""
    global _HOST_SCRATCH_ROOT_CACHE
    if _HOST_SCRATCH_ROOT_CACHE:
        return _HOST_SCRATCH_ROOT_CACHE
    explicit = (os.environ.get("SANDBOX_HOST_SCRATCH_DIR") or "").strip()
    if explicit:
        _HOST_SCRATCH_ROOT_CACHE = explicit
        return explicit
    try:
        self_c = client.containers.get(socket.gethostname())
        for m in self_c.attrs.get("Mounts") or []:
            if m.get("Destination") == "/app/scratch" and m.get("Source"):
                _HOST_SCRATCH_ROOT_CACHE = str(m["Source"])
                return _HOST_SCRATCH_ROOT_CACHE
    except Exception:
        pass
    return SANDBOX_SCRATCH_ROOT


def _resolve_scratch_subpath(
    raw_path: str,
    client: docker.DockerClient,
    *,
    create_if_missing: bool = False,
) -> Tuple[Path, str]:
    """
    Strictly jail a path under SANDBOX_SCRATCH_ROOT, rejecting '..', symlinks, and root itself.
    Returns (container_path, host_bind_source_path).
    """
    if not raw_path or "\x00" in raw_path:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail="Invalid scratch path.")

    normalized = raw_path.replace("\\", "/").strip()
    if ".." in Path(normalized).parts:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail="Path traversal '..' is forbidden in workspace_path.")

    root_p = Path(SANDBOX_SCRATCH_ROOT)
    candidate_p = Path(normalized)
    if not candidate_p.is_absolute():
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail="workspace_path must be an absolute path inside /app/scratch.")

    try:
        rel_parts = candidate_p.relative_to(root_p).parts
    except ValueError:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail="workspace_path must reside strictly inside /app/scratch.")

    if not rel_parts:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail="workspace_path cannot be the scratch root itself.")

    # Reject any symlink component from scratch root down to target
    cur = root_p
    for part in rel_parts:
        cur = cur / part
        if cur.is_symlink():
            raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail="Symlinks are forbidden in sandbox workspace_path.")

    if create_if_missing and not candidate_p.exists():
        candidate_p.mkdir(parents=True, exist_ok=True)

    real_target = Path(os.path.realpath(str(candidate_p)))
    try:
        real_rel = real_target.relative_to(root_p)
    except ValueError:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail="Resolved workspace_path escapes /app/scratch.")
    if not real_rel.parts:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail="workspace_path cannot resolve to scratch root.")
    if not real_target.exists():
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail="workspace_path does not exist inside /app/scratch.")

    host_root = _get_host_scratch_root(client)
    if ":" in host_root or "\\" in host_root:
        host_bind = str(PureWindowsPath(host_root).joinpath(*real_rel.parts))
    else:
        host_bind = str(PurePosixPath(host_root).joinpath(*real_rel.parts))
    return real_target, host_bind


@app.get("/health")
def health():
    return {
        "status": "healthy",
        "service": "astra_sandbox_runner",
        "socket_proxy_mode": bool(os.environ.get("DOCKER_HOST")),
        "mock_network": SANDBOX_MOCK_NETWORK,
        "allowed_images": sorted(ALLOWED_IMAGES),
    }


def _has_symlink_recursive(root: Path) -> bool:
    if root.is_symlink():
        return True
    if not root.is_dir():
        return False
    for cur_root, dirs, files in os.walk(root, followlinks=False):
        cur_p = Path(cur_root)
        if any((cur_p / d).is_symlink() for d in dirs) or any((cur_p / f).is_symlink() for f in files):
            return True
    return False


_APR_JOB_ID_RE = re.compile(r"^[A-Za-z0-9_]{1,64}$")


@app.post("/execute/scratch/{job_id}/cleanup", dependencies=[Depends(verify_service_token)])
def cleanup_apr_scratch_dir(job_id: str):
    """Remove an APR scratch job directory (including uid-10001 container-owned files)."""
    if not _APR_JOB_ID_RE.match(job_id):
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail="Invalid job_id.")
    apr_root = Path(SANDBOX_SCRATCH_ROOT) / "apr"
    target = apr_root / job_id
    if target.is_symlink():
        target.unlink(missing_ok=True)
        return {"status": "cleaned", "job_id": job_id}
    if target.exists():
        real_t = Path(os.path.realpath(str(target)))
        real_apr = Path(os.path.realpath(str(apr_root)))
        if not real_t.is_relative_to(real_apr) or real_t == real_apr:
            raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail="Scratch cleanup path escapes /app/scratch/apr.")
        _rmtree_force_owned(real_t)
    return {"status": "cleaned", "job_id": job_id}


@app.get("/execute/containers", dependencies=[Depends(verify_service_token)])
def list_active_exec_containers():
    """Return currently active ephemeral sandbox_exec containers (dev/test verification only)."""
    env_name = (os.environ.get("ENVIRONMENT") or "development").strip().lower()
    if env_name not in {"development", "dev", "test", "local"}:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Not found")
    try:
        client = docker.from_env()
    except DockerException as exc:
        raise HTTPException(status_code=status.HTTP_500_INTERNAL_SERVER_ERROR, detail=f"Docker daemon connection failed: {exc}")
    containers = client.containers.list(all=True, filters={"label": "astra.service=sandbox_exec"})
    return {
        "active_containers": [
            {"id": c.id[:12], "name": c.name, "status": c.status}
            for c in containers
        ]
    }


@app.post("/execute", response_model=SandboxExecutionResponse, dependencies=[Depends(verify_service_token)])
def execute_sandbox(payload: SandboxExecutionRequest):
    """
    Spawns an ephemeral, resource-constrained container to execute the provided command.
    Enforces image allowlist, scratch-jailed non-symlink mounts, entrypoint=[], network_mode=none,
    non-root user, read-only rootfs, dropped capabilities, ulimits, and hard timeout removal.
    """
    if payload.image not in ALLOWED_IMAGES:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail=f"Image '{payload.image}' is not in ALLOWED_IMAGES.",
        )

    try:
        client = docker.from_env()
    except DockerException as exc:
        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            detail=f"Docker daemon connection failed: {exc}"
        )

    volumes: Dict[str, Dict[str, str]] = {}
    working_dir = "/workspace_work"

    if payload.workspace_path is not None:
        _, host_ws = _resolve_scratch_subpath(payload.workspace_path, client)
        ws_mode = "rw" if payload.workspace_writable else "ro"
        volumes[host_ws] = {"bind": "/workspace", "mode": ws_mode}
        working_dir = "/workspace"

    if payload.ro_overlays:
        if payload.overlay_root is None or payload.workspace_path is None:
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail="overlay_root and workspace_path are required when ro_overlays are specified.",
            )
        overlay_container_root, _ = _resolve_scratch_subpath(payload.overlay_root, client)
        for rel_raw in payload.ro_overlays:
            rel_norm = rel_raw.replace("\\", "/").strip().lstrip("/")
            if not rel_norm or ".." in Path(rel_norm).parts or "\x00" in rel_norm:
                raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail="Invalid ro_overlay relative path.")
            overlay_item = overlay_container_root / rel_norm
            if overlay_item.is_symlink() or not overlay_item.exists() or _has_symlink_recursive(overlay_item):
                raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail=f"Invalid overlay path '{rel_norm}'.")
            _, host_overlay = _resolve_scratch_subpath(str(overlay_item), client)
            volumes[host_overlay] = {"bind": f"/workspace/{rel_norm}", "mode": "ro"}

    if payload.output_path is not None:
        runner_out_dir, host_out = _resolve_scratch_subpath(
            payload.output_path, client, create_if_missing=True
        )
        try:
            os.chown(runner_out_dir, 10001, 1000)
            os.chmod(runner_out_dir, 0o2770)
        except OSError as exc:
            raise HTTPException(
                status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
                detail=f"Failed to configure sandbox output directory permissions: {exc}",
            ) from exc
        volumes[host_out] = {"bind": "/junit_out", "mode": "rw"}

    container_env = payload.environment.copy() if payload.environment else {}
    container_env["PYTHONUNBUFFERED"] = "1"

    start_time = time.time()
    container = None
    timed_out = False
    oom_killed = False

    try:
        try:
            container = client.containers.create(
                image=payload.image,
                entrypoint=[],
                command=payload.command,
                name=f"astra-sandbox-exec-{uuid.uuid4().hex[:12]}",
                network_mode="none",  # Complete network isolation
                mem_limit=f"{payload.memory_limit_mb}m",
                memswap_limit=f"{payload.memory_limit_mb}m",
                nano_cpus=int(payload.cpu_quota * 1_000_000_000),
                pids_limit=payload.pids_limit,
                ulimits=[
                    Ulimit(name="nofile", soft=256, hard=512),
                    Ulimit(name="nproc", soft=payload.pids_limit, hard=payload.pids_limit),
                    Ulimit(name="fsize", soft=50 * 1024 * 1024, hard=50 * 1024 * 1024),
                ],
                user="10001:10001",  # Non-root unprivileged execution
                read_only=True,     # Read-only root filesystem
                security_opt=["no-new-privileges:true"],
                cap_drop=["ALL"],
                tmpfs={
                    "/tmp": "rw,noexec,nosuid,size=64m",
                    "/workspace_work": "rw,noexec,nosuid,size=128m",
                },
                volumes=volumes,
                working_dir=working_dir,
                environment=container_env,
                labels={
                    "astra.service": "sandbox_exec",
                    "astra.ephemeral": "true",
                    "astra.created_at": str(time.time()),
                },
                detach=True
            )
        except (ImageNotFound, NotFound) as exc:
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail=f"Allowlisted image '{payload.image}' is not available locally in Docker.",
            ) from exc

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

    except HTTPException:
        raise
    except Exception as exc:
        duration_ms = round((time.time() - start_time) * 1000, 2)
        return SandboxExecutionResponse(
            exit_code=1,
            stdout="",
            stderr=f"Sandbox runner error: {str(exc)}",
            duration_ms=duration_ms,
            timed_out=False,
            oom_killed=False,
            infrastructure_error=True,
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

def _probe_host_for_mock_bind() -> str:
    if SANDBOX_MOCK_BIND_HOST in {"127.0.0.1", "0.0.0.0", "localhost"}:
        return "host.docker.internal"
    return SANDBOX_MOCK_BIND_HOST


@app.post("/server/start", response_model=MockServerStatusResponse, dependencies=[Depends(verify_service_token)])
def start_mock_server(payload: MockServerStartRequest):
    """
    Spawns an isolated, non-root, resource-constrained container running the baked mock server template.
    Uses dedicated SANDBOX_MOCK_NETWORK and binds published ports to SANDBOX_MOCK_BIND_HOST (127.0.0.1 default).
    """
    mock_image = "astra-sandbox_runner:latest"
    if mock_image not in ALLOWED_IMAGES:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail=f"Mock server image '{mock_image}' is not allowlisted.",
        )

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
            image=mock_image,
            entrypoint=[],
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
            ulimits=[
                Ulimit(name="nofile", soft=256, hard=512),
                Ulimit(name="nproc", soft=payload.pids_limit, hard=payload.pids_limit),
                Ulimit(name="fsize", soft=50 * 1024 * 1024, hard=50 * 1024 * 1024),
            ],
            ports={f"{payload.port}/tcp": (SANDBOX_MOCK_BIND_HOST, payload.port)},
            network=SANDBOX_MOCK_NETWORK,
            labels={
                "astra.service": "mock_server",
                "astra.project_id": payload.project_id,
                "astra.port": str(payload.port),
                "astra.mode": payload.mode,
                "astra.network": SANDBOX_MOCK_NETWORK,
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

    # 3. Wait for readiness probe via host-bound loopback/gateway
    probe_host = _probe_host_for_mock_bind()
    ready = False
    start_wait = time.time()
    health_url = f"http://{probe_host}:{payload.port}/health"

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
        base_url=f"http://{SANDBOX_MOCK_BIND_HOST}:{payload.port}",
        internal_url=f"http://{probe_host}:{payload.port}",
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
    probe_host = _probe_host_for_mock_bind()

    return MockServerStatusResponse(
        project_id=project_id,
        status="RUNNING",
        port=port,
        container_id=container.id[:12],
        container_name=container_name,
        base_url=f"http://{SANDBOX_MOCK_BIND_HOST}:{port}" if port else None,
        internal_url=f"http://{probe_host}:{port}" if port else None,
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
