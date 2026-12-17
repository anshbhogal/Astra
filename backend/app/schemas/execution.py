import os
import uuid
from datetime import datetime
from enum import Enum
from typing import Optional, List, Dict, Any
from pydantic import BaseModel, Field, ConfigDict, field_validator, model_validator
from app.models.domain import TestRunStatus, TestOutcome, TestType


class TestSuiteGenerateRequest(BaseModel):
    name: Optional[str] = Field(None, description="Optional custom name for the synthetic test suite")
    analysis_id: Optional[uuid.UUID] = Field(None, description="Optional specific analysis snapshot ID")


class TestSuiteResponse(BaseModel):
    id: uuid.UUID
    project_id: uuid.UUID
    analysis_id: Optional[uuid.UUID] = None
    name: str
    description: Optional[str] = None
    total_cases: int
    version: str
    is_immutable: bool
    created_at: datetime
    updated_at: datetime

    model_config = {"from_attributes": True}


class TestSuiteListResponse(BaseModel):
    items: List[TestSuiteResponse]
    total: int
    page: int
    page_size: int


class TestRunCreateRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    suite_id: uuid.UUID
    use_sandbox_server: bool = Field(False, description="Run against the project's managed sandbox mock server")
    target_base_url: Optional[str] = Field(None, description="Target application base URL (EXTERNAL mode only)")
    environment_type: Optional[str] = Field(None, description="Disallowed override; server enforces EXTERNAL unless use_sandbox_server=True")
    health_check_path: Optional[str] = Field("/health", description="Pre-flight liveness check endpoint")

    @field_validator("environment_type")
    @classmethod
    def _reject_environment_override(cls, v: Optional[str]) -> Optional[str]:
        if v is not None:
            raise ValueError("environment_type is controlled by server configuration.")
        return None

    @model_validator(mode="after")
    def _validate_sandbox_target_policy(self) -> "TestRunCreateRequest":
        if self.use_sandbox_server and self.target_base_url is not None:
            raise ValueError("target_base_url cannot be specified when use_sandbox_server=True; the server uses the project's managed sandbox server.")
        return self


class TestResultResponse(BaseModel):
    id: uuid.UUID
    test_run_id: uuid.UUID
    test_case_id: uuid.UUID
    endpoint: str
    method: str
    test_type: TestType
    outcome: TestOutcome
    status_code: Optional[int] = None
    request_data: Dict[str, Any]
    response_data: Optional[Dict[str, Any]] = None
    response_body_truncated: bool
    execution_time_ms: float
    assertion_failures: List[Dict[str, Any]]
    error_message: Optional[str] = None
    created_at: datetime

    model_config = {"from_attributes": True}


class TestResultListResponse(BaseModel):
    items: List[TestResultResponse]
    total: int
    page: int
    page_size: int


class TestRunResponse(BaseModel):
    id: uuid.UUID
    project_id: uuid.UUID
    suite_id: uuid.UUID
    status: TestRunStatus
    total_tests: int
    passed_tests: int
    failed_tests: int
    error_tests: int
    duration_ms: float
    target_environment: Dict[str, Any]
    triggered_by: Optional[uuid.UUID] = None
    error_message: Optional[str] = None
    started_at: Optional[datetime] = None
    completed_at: Optional[datetime] = None
    created_at: datetime

    model_config = {"from_attributes": True}


class TestRunListResponse(BaseModel):
    items: List[TestRunResponse]
    total: int
    page: int
    page_size: int


class TestCaseResponse(BaseModel):
    id: uuid.UUID
    suite_id: uuid.UUID
    endpoint_id: Optional[uuid.UUID] = None
    name: str
    test_type: TestType
    specification: Dict[str, Any]
    execution_order: int
    created_at: datetime

    model_config = {"from_attributes": True}


class TestCaseListResponse(BaseModel):
    items: List[TestCaseResponse]
    total: int


class SandboxServerMode(str, Enum):
    HYBRID = "HYBRID"
    ENDPOINT_SANDBOX = "ENDPOINT_SANDBOX"


_MOCK_PORT_MIN = int(os.environ.get("SANDBOX_MOCK_PORT_MIN", "20000"))
_MOCK_PORT_MAX = int(os.environ.get("SANDBOX_MOCK_PORT_MAX", "29999"))
_COMPOSE_PUBLISHED_PORTS = frozenset({5432, 5433, 6379, 8000, 8001, 3000, 2375})


class SandboxStartRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    port: Optional[int] = Field(
        None,
        ge=_MOCK_PORT_MIN,
        le=_MOCK_PORT_MAX,
        description=f"Port between {_MOCK_PORT_MIN} and {_MOCK_PORT_MAX} (excluding compose service ports); defaults to auto-allocated free port",
    )
    mode: SandboxServerMode = Field(default=SandboxServerMode.HYBRID, description="Fixed sandbox execution mode: HYBRID or ENDPOINT_SANDBOX")

    @field_validator("port")
    @classmethod
    def _reject_compose_ports(cls, value: Optional[int]) -> Optional[int]:
        if value is not None and value in _COMPOSE_PUBLISHED_PORTS:
            raise ValueError(f"Port {value} is reserved for docker-compose services")
        return value

