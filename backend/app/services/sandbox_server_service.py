"""
ASTRA Sandbox Server Service (Containerized Lifecycle — P0.5).
Manages project mock-server containers through the authenticated sandbox_runner service.
Guarantees zero host-side execution of untrusted mock scripts.
"""

import os
import re
import socket
import uuid
from datetime import datetime, timezone
from typing import Dict, Any, Optional
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.models.domain import Project, DiscoveredEndpoint, ProjectAnalysis
from engine.execution.sandbox_client import SandboxClient, SandboxUnavailableError


def utc_now() -> datetime:
    return datetime.now(timezone.utc)


SANDBOX_MOCK_PORT_MIN = int(os.environ.get("SANDBOX_MOCK_PORT_MIN", "20000"))
SANDBOX_MOCK_PORT_MAX = int(os.environ.get("SANDBOX_MOCK_PORT_MAX", "29999"))
COMPOSE_PUBLISHED_PORTS = frozenset({5432, 5433, 6379, 8000, 8001, 3000, 2375})


def is_port_in_use(port: int) -> bool:
    """Check whether a port is currently listening or bound."""
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
        s.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        try:
            s.bind(("0.0.0.0", port))
            return False
        except OSError:
            return True


def find_available_port(
    start_port: int = SANDBOX_MOCK_PORT_MIN,
    end_port: int = SANDBOX_MOCK_PORT_MAX + 1,
    excluded_ports: Optional[set] = None,
) -> int:
    """Dynamically scan sockets inside SANDBOX_MOCK_PORT_MIN..SANDBOX_MOCK_PORT_MAX, avoiding compose ports."""
    excluded = set(excluded_ports or []) | COMPOSE_PUBLISHED_PORTS
    low = max(SANDBOX_MOCK_PORT_MIN, start_port)
    high = min(SANDBOX_MOCK_PORT_MAX + 1, end_port)
    for port in range(low, high):
        if port in excluded:
            continue
        if not is_port_in_use(port):
            return port

    raise RuntimeError(f"No available mock-server port found in range {low}-{high - 1}")


class SandboxServerService:
    """
    Orchestrates the lifecycle of containerized mock servers.
    All execution, port binding, and process lifecycles are delegated to the
    isolated astra_sandbox_runner Docker service.
    """

    _client: Optional[SandboxClient] = None

    @classmethod
    def _validate_port(cls, port: int) -> int:
        if port in COMPOSE_PUBLISHED_PORTS:
            raise ValueError(f"Port {port} is reserved for docker-compose services")
        if port < SANDBOX_MOCK_PORT_MIN or port > SANDBOX_MOCK_PORT_MAX:
            raise ValueError(
                f"Mock-server port {port} is outside allowed range {SANDBOX_MOCK_PORT_MIN}-{SANDBOX_MOCK_PORT_MAX}"
            )
        return port

    @classmethod
    def _get_client(cls) -> SandboxClient:
        if cls._client is None:
            from app.core.config import settings

            runner_url = os.environ.get("SANDBOX_RUNNER_URL", "http://sandbox_runner:8001")
            token = os.environ.get("SANDBOX_SERVICE_TOKEN") or settings.SANDBOX_SERVICE_TOKEN
            cls._client = SandboxClient(runner_url=runner_url, service_token=token)
        return cls._client

    @classmethod
    def get_suggested_port(cls) -> int:
        """Finds an available free port in 20000-29999 after triggering cleanup of expired containers."""
        try:
            cls._get_client().cleanup_expired_servers()
        except SandboxUnavailableError:
            raise
        except Exception:
            pass
        excluded = set()
        try:
            excluded = set(cls._get_client().get_allocated_ports())
        except SandboxUnavailableError:
            raise
        except Exception:
            pass
        return find_available_port(SANDBOX_MOCK_PORT_MIN, SANDBOX_MOCK_PORT_MAX + 1, excluded_ports=excluded)

    @classmethod
    def get_server_status(cls, project_id: str) -> Dict[str, Any]:
        """Queries the sandbox runner for the container status of the project mock server."""
        return cls._get_client().get_mock_server_status(str(project_id))

    @classmethod
    async def stop_server(cls, project_id: str) -> Dict[str, Any]:
        """Instructs the sandbox runner to terminate and destroy the mock server container."""
        return cls._get_client().stop_mock_server(str(project_id))

    @classmethod
    async def start_server(
        cls,
        db: AsyncSession,
        project_id: uuid.UUID,
        port: Optional[int] = None,
        mode: str = "HYBRID"
    ) -> Dict[str, Any]:
        """
        Synthesizes mock server logic from discovered endpoints and dispatches a containerized
        server startup request to the sandbox runner service.
        """
        pid_str = str(project_id)

        # 1. Terminate existing container if any
        await cls.stop_server(pid_str)

        # 2. Validate explicit port or allocate free port in allowed range
        target_port = cls._validate_port(port) if port is not None else cls.get_suggested_port()

        # 3. Retrieve project and discovered endpoints
        stmt_proj = select(Project).where(Project.id == project_id)
        res_proj = await db.execute(stmt_proj)
        project = res_proj.scalar_one_or_none()
        if not project:
            raise ValueError(f"Project with ID '{project_id}' not found.")

        stmt_analysis = (
            select(ProjectAnalysis)
            .where(ProjectAnalysis.project_id == project_id)
            .order_by(ProjectAnalysis.created_at.desc())
        )
        res_analysis = await db.execute(stmt_analysis)
        analysis = res_analysis.scalars().first()

        endpoints = []
        if analysis:
            stmt_ep = select(DiscoveredEndpoint).where(DiscoveredEndpoint.analysis_id == analysis.id)
            endpoints = (await db.execute(stmt_ep)).scalars().all()

        mode_upper = mode.upper().strip()
        if mode_upper not in ["HYBRID", "ENDPOINT_SANDBOX"]:
            mode_upper = "HYBRID"
        chosen_mode = mode_upper

        endpoints_data = [
            {
                "path": ep.path,
                "method": ep.method,
                "function_name": ep.function_name,
                "parameters": (ep.parameters or [])[:50] if isinstance(ep.parameters, list) else [],
                "summary": f"{ep.method} {ep.path}"[:256],
            }
            for ep in endpoints[:200]
        ]

        # 4. Validate project_name strictly and pass structured endpoint data only (zero code generation)
        safe_project_name = cls.validate_project_name(project.name)

        # 5. Dispatch container launch to isolated sandbox runner
        return cls._get_client().start_mock_server(
            project_id=pid_str,
            port=target_port,
            project_name=safe_project_name,
            endpoints=endpoints_data,
            mode=chosen_mode,
            timeout_seconds=1800,  # 30-minute automated expiry
            memory_limit_mb=512,
            pids_limit=64,
            cpu_quota=1.0,
        )

    PROJECT_NAME_PATTERN = re.compile(r"^[A-Za-z0-9 _.-]{1,80}$")

    @classmethod
    def validate_project_name(cls, project_name: Optional[str]) -> str:
        """Validate project name against strict safe character allowlist before mock dispatch."""
        cleaned = (project_name or "").strip()
        if not cleaned or not cls.PROJECT_NAME_PATTERN.match(cleaned):
            raise ValueError("Invalid project_name: only alphanumeric characters, spaces, '_', '.', and '-' (max 80 chars) are allowed.")
        return cleaned
