"""
ASTRA Sandbox Runner Client.
Interface used by backend services, Celery workers, and test execution adapters
to execute repository code in isolated, ephemeral sandbox containers.
"""

import logging
import os
from typing import Dict, List, Optional, Any
import httpx
from pydantic import BaseModel

logger = logging.getLogger("astra.sandbox_client")


class SandboxUnavailableError(RuntimeError):
    """Raised when the isolated sandbox runner is unreachable, unhealthy, or fails internally."""


class SandboxRequestError(RuntimeError):
    """Raised when the isolated sandbox runner rejects the request (HTTP 4xx)."""


class SandboxResult(BaseModel):
    exit_code: int
    stdout: str
    stderr: str
    duration_ms: float
    timed_out: bool
    oom_killed: bool
    infrastructure_error: bool = False


class SandboxClient:
    """Client for dispatching execution jobs to the internal sandbox_runner service."""

    DEFAULT_CONNECT_TIMEOUT_SECONDS = 3.0

    def __init__(
        self,
        runner_url: Optional[str] = None,
        service_token: Optional[str] = None,
        connect_timeout_seconds: float = DEFAULT_CONNECT_TIMEOUT_SECONDS,
    ):
        self.runner_url = runner_url or os.environ.get("SANDBOX_RUNNER_URL", "http://sandbox_runner:8001")
        self.service_token = service_token or os.environ.get("SANDBOX_SERVICE_TOKEN", "astra_sandbox_runner_internal_token_2026")
        self.connect_timeout_seconds = connect_timeout_seconds

    def _client_timeout(self, total_seconds: float) -> httpx.Timeout:
        """Build an httpx.Timeout enforcing a bounded connect timeout on all runner calls."""
        return httpx.Timeout(total_seconds, connect=self.connect_timeout_seconds)

    def _request_runner(
        self,
        method: str,
        path: str,
        *,
        total_timeout: float,
        operation: str,
        json_payload: Optional[Dict[str, Any]] = None,
    ) -> Dict[str, Any]:
        headers = {"X-Sandbox-Token": self.service_token}
        if json_payload is not None:
            headers["Content-Type"] = "application/json"
        try:
            with httpx.Client(timeout=self._client_timeout(total_timeout)) as client:
                if method == "GET":
                    resp = client.get(f"{self.runner_url}{path}", headers=headers)
                else:
                    resp = client.post(f"{self.runner_url}{path}", json=json_payload, headers=headers)
                if resp.status_code == 200:
                    return resp.json()
                error_detail = resp.text[:200]
                try:
                    error_detail = resp.json().get("detail", error_detail)
                except Exception:
                    pass
                if 400 <= resp.status_code < 500:
                    raise SandboxRequestError(
                        f"Sandbox runner rejected {operation} request (HTTP {resp.status_code}): {error_detail}"
                    )
                raise SandboxUnavailableError(
                    f"Sandbox runner failed during {operation} (HTTP {resp.status_code}): {error_detail}"
                )
        except (SandboxRequestError, SandboxUnavailableError):
            raise
        except Exception as exc:
            raise SandboxUnavailableError(
                f"Sandbox runner unreachable during {operation} ({type(exc).__name__}): {exc}"
            ) from exc

    def execute(
        self,
        command: List[str],
        workspace_path: Optional[str] = None,
        timeout_seconds: int = 30,
        environment: Optional[Dict[str, str]] = None,
        image: str = "python:3.11-slim",
        memory_limit_mb: int = 512,
        pids_limit: int = 128,
        cpu_quota: float = 1.0,
        workspace_writable: bool = False,
        overlay_root: Optional[str] = None,
        ro_overlays: Optional[List[str]] = None,
        output_path: Optional[str] = None,
    ) -> SandboxResult:
        """Dispatches execution to the sandbox_runner container."""
        headers = {
            "X-Sandbox-Token": self.service_token,
            "Content-Type": "application/json"
        }
        payload: Dict[str, Any] = {
            "command": command,
            "workspace_path": workspace_path,
            "timeout_seconds": timeout_seconds,
            "environment": environment or {},
            "image": image,
            "memory_limit_mb": memory_limit_mb,
            "pids_limit": pids_limit,
            "cpu_quota": cpu_quota
        }
        if workspace_writable:
            payload["workspace_writable"] = True
        if overlay_root is not None:
            payload["overlay_root"] = overlay_root
        if ro_overlays:
            payload["ro_overlays"] = list(ro_overlays)
        if output_path is not None:
            payload["output_path"] = output_path

        try:
            with httpx.Client(timeout=self._client_timeout(float(timeout_seconds + 10))) as client:
                resp = client.post(f"{self.runner_url}/execute", json=payload, headers=headers)
                if resp.status_code == 200:
                    data = resp.json()
                    result = SandboxResult(**data)
                    if result.infrastructure_error:
                        raise SandboxUnavailableError(
                            result.stderr or "Sandbox runner reported an infrastructure error."
                        )
                    return result
                if resp.status_code >= 500:
                    raise SandboxUnavailableError(
                        f"Sandbox runner unavailable (HTTP {resp.status_code}): {resp.text[:200]}"
                    )
                raise SandboxRequestError(
                    f"Sandbox runner rejected request (HTTP {resp.status_code}): {resp.text[:200]}"
                )
        except (SandboxUnavailableError, SandboxRequestError):
            raise
        except Exception as exc:
            env_name = (os.environ.get("ENVIRONMENT") or "development").strip().lower()
            allow_unsafe = (
                os.environ.get("ASTRA_ALLOW_UNSAFE_LOCAL_EXECUTION") == "1"
                and env_name in {"development", "dev", "test", "local"}
            )
            if not allow_unsafe:
                logger.error(
                    "Sandbox runner unavailable (%s); unsafe local execution fallback is disabled.",
                    type(exc).__name__,
                )
                raise SandboxUnavailableError(
                    f"Sandbox runner unavailable ({type(exc).__name__}); unsafe local execution fallback is disabled."
                ) from exc
            logger.warning(
                "SECURITY WARNING: Sandbox runner unreachable (%s); executing locally under ASTRA_ALLOW_UNSAFE_LOCAL_EXECUTION=1 in '%s' environment.",
                type(exc).__name__,
                env_name,
            )
            return self._local_isolated_execute(command, workspace_path, timeout_seconds, environment)

    def _local_isolated_execute(
        self,
        command: List[str],
        workspace_path: Optional[str],
        timeout_seconds: int,
        environment: Optional[Dict[str, str]]
    ) -> SandboxResult:
        import subprocess
        import time

        start = time.time()
        env: Dict[str, str] = {}
        if "PATH" in os.environ:
            env["PATH"] = os.environ["PATH"]
        if "LANG" in os.environ:
            env["LANG"] = os.environ["LANG"]
        if environment and environment.get("PYTHONPATH"):
            env["PYTHONPATH"] = environment["PYTHONPATH"]
        elif os.environ.get("PYTHONPATH"):
            env["PYTHONPATH"] = os.environ["PYTHONPATH"]

        try:
            proc = subprocess.run(
                command,
                cwd=workspace_path if workspace_path and os.path.exists(workspace_path) else None,
                capture_output=True,
                text=True,
                timeout=timeout_seconds,
                env=env
            )
            duration_ms = round((time.time() - start) * 1000, 2)
            return SandboxResult(
                exit_code=proc.returncode,
                stdout=proc.stdout or "",
                stderr=proc.stderr or "",
                duration_ms=duration_ms,
                timed_out=False,
                oom_killed=False
            )
        except subprocess.TimeoutExpired as exc:
            duration_ms = round((time.time() - start) * 1000, 2)
            return SandboxResult(
                exit_code=124,
                stdout=exc.stdout or "" if isinstance(exc.stdout, str) else "",
                stderr="[ASTRA LOCAL TIMEOUT] Execution exceeded allocated limit.",
                duration_ms=duration_ms,
                timed_out=True,
                oom_killed=False
            )
        except Exception as exc:
            raise SandboxUnavailableError(
                f"Local unsafe sandbox execution failed: {exc}"
            ) from exc

    def start_mock_server(
        self,
        project_id: str,
        port: int,
        project_name: str = "Project",
        endpoints: Optional[List[Dict[str, Any]]] = None,
        mode: str = "HYBRID",
        timeout_seconds: int = 1800,
        memory_limit_mb: int = 512,
        pids_limit: int = 64,
        cpu_quota: float = 1.0,
    ) -> Dict[str, Any]:
        """Dispatches an ephemeral mock server container launch request to the sandbox runner."""
        headers = {
            "X-Sandbox-Token": self.service_token,
            "Content-Type": "application/json"
        }
        payload = {
            "project_id": str(project_id),
            "endpoints": endpoints or [],
            "port": port,
            "project_name": project_name,
            "mode": mode,
            "timeout_seconds": timeout_seconds,
            "memory_limit_mb": memory_limit_mb,
            "pids_limit": pids_limit,
            "cpu_quota": cpu_quota
        }
        return self._request_runner(
            "POST",
            "/server/start",
            total_timeout=15.0,
            operation="mock server startup",
            json_payload=payload,
        )

    def get_mock_server_status(self, project_id: str) -> Dict[str, Any]:
        """Queries the sandbox runner for the live status of a project's mock server container."""
        return self._request_runner(
            "GET",
            f"/server/{project_id}/status",
            total_timeout=5.0,
            operation="mock server status check",
        )

    def stop_mock_server(self, project_id: str) -> Dict[str, Any]:
        """Instructs the sandbox runner to terminate and destroy a project's mock server container."""
        return self._request_runner(
            "POST",
            f"/server/{project_id}/stop",
            total_timeout=5.0,
            operation="mock server stop",
        )

    def cleanup_expired_servers(self) -> Dict[str, Any]:
        """Instructs the sandbox runner to purge any orphaned or expired mock server containers."""
        return self._request_runner(
            "POST",
            "/server/cleanup",
            total_timeout=5.0,
            operation="mock server cleanup",
        )

    def get_allocated_ports(self) -> List[int]:
        """Queries the sandbox runner for ports currently allocated to active mock servers."""
        data = self._request_runner(
            "GET",
            "/server/allocated-ports",
            total_timeout=5.0,
            operation="allocated ports lookup",
        )
        return data.get("allocated_ports", [])

    def cleanup_apr_scratch(self, job_id: str) -> None:
        """Ask the root-owned sandbox_runner to remove uid-10001 APR scratch files cleanly."""
        self._request_runner(
            "POST",
            f"/execute/scratch/{job_id}/cleanup",
            total_timeout=10.0,
            operation="APR scratch cleanup",
        )
