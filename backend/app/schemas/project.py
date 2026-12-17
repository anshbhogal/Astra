import uuid
from datetime import datetime
from typing import Optional, List
from pydantic import BaseModel, Field, field_validator

from app.models.domain import LanguageFramework, UserRole
from app.schemas.auth import UserResponse
from engine.analyzer.repo_cloner import redact_url, validate_repository_url


class ProjectMemberResponse(BaseModel):
    id: uuid.UUID
    project_id: uuid.UUID
    user_id: uuid.UUID
    role: UserRole
    created_at: datetime
    user: Optional[UserResponse] = None

    model_config = {"from_attributes": True}


class ProjectMemberAssign(BaseModel):
    user_id: uuid.UUID
    role: UserRole


class ProjectTeamBulkAssign(BaseModel):
    members: List[ProjectMemberAssign]


class ProjectCreate(BaseModel):
    name: str = Field(..., min_length=2, max_length=100)
    description: Optional[str] = None
    repository_url: str = Field(..., min_length=5, max_length=500)
    default_branch: str = Field(default="main", min_length=1, max_length=100)
    language_framework: LanguageFramework
    workspace_id: Optional[uuid.UUID] = None

    @field_validator("repository_url")
    def validate_repo_url(cls, v: str) -> str:
        try:
            return validate_repository_url(v)
        except ValueError as exc:
            raise ValueError(redact_url(str(exc))) from exc


class ProjectUpdate(BaseModel):
    name: Optional[str] = Field(None, min_length=2, max_length=100)
    description: Optional[str] = None
    repository_url: Optional[str] = Field(None, min_length=5, max_length=500)
    default_branch: Optional[str] = Field(None, min_length=1, max_length=100)
    language_framework: Optional[LanguageFramework] = None

    @field_validator("repository_url")
    def validate_repo_url_optional(cls, v: Optional[str]) -> Optional[str]:
        if v is None:
            return None
        try:
            return validate_repository_url(v)
        except ValueError as exc:
            raise ValueError(redact_url(str(exc))) from exc


class ProjectResponse(BaseModel):
    id: uuid.UUID
    name: str
    description: Optional[str] = None
    repository_url: str
    default_branch: str
    language_framework: LanguageFramework
    owner_id: uuid.UUID
    owner: Optional[UserResponse] = None
    members: Optional[List[ProjectMemberResponse]] = None
    webhook_secret_configured: bool = False
    repo_token_configured: bool = False
    created_at: datetime
    updated_at: datetime

    model_config = {"from_attributes": True}


class ProjectCreateResponse(ProjectResponse):
    """Returned once on creation so caller receives the generated per-project webhook secret."""
    webhook_secret: str


class WebhookSecretRotateResponse(BaseModel):
    project_id: uuid.UUID
    webhook_secret: str
    rotated_at: datetime


class ProjectRepoTokenRequest(BaseModel):
    token: str = Field(..., min_length=4, max_length=512)


class ProjectRepoTokenStatusResponse(BaseModel):
    project_id: uuid.UUID
    repo_token_configured: bool


class ProjectListResponse(BaseModel):
    items: List[ProjectResponse]
    total: int
    skip: int
    limit: int
