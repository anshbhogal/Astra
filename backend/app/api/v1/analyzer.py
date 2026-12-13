import uuid
from typing import Optional
from fastapi import APIRouter, Depends, status, Query, HTTPException
from sqlalchemy.ext.asyncio import AsyncSession

from app.db.session import get_db
from app.schemas.analyzer import (
    AnalysisTriggerRequest,
    AnalysisResponse,
    EndpointCatalogResponse,
    KnowledgeGraphResponse,
    DiscoveredEndpointResponse,
    KnowledgeGraphNode,
    KnowledgeGraphEdge,
    DiscoveredFunctionResponse,
    FunctionCatalogResponse,
    UnitTestRunResponse
)
from app.services import analyzer_service
from app.core.permissions import require_project_access
from app.core.security import get_current_user
from app.core.rbac import require_roles
from app.models.domain import Project, User, UserRole

router = APIRouter(prefix="/projects", tags=["Analyzer"])


@router.post("/{project_id}/analyze", response_model=AnalysisResponse, status_code=status.HTTP_202_ACCEPTED)
async def trigger_analysis(
    project_id: uuid.UUID,
    payload: Optional[AnalysisTriggerRequest] = None,
    db: AsyncSession = Depends(get_db),
    current_user: User = require_roles([UserRole.ADMIN, UserRole.DEVELOPER, UserRole.TESTER]),
    _proj: Project = require_project_access(allowed_roles=[UserRole.ADMIN, UserRole.DEVELOPER, UserRole.TESTER]),
):
    """Trigger static code analysis for a project repository."""
    branch = payload.branch if payload else None
    analysis = await analyzer_service.trigger_project_analysis(db, project_id, branch, current_user)
    return analysis


@router.get("/{project_id}/analysis", response_model=Optional[AnalysisResponse])
async def get_latest_analysis(
    project_id: uuid.UUID,
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(get_current_user)
):
    """Retrieve the latest analysis status for a project."""
    analysis = await analyzer_service.get_latest_project_analysis(db, project_id, current_user)
    if not analysis:
        return None
    return analysis


@router.get("/{project_id}/endpoints", response_model=EndpointCatalogResponse)
async def list_discovered_endpoints(
    project_id: uuid.UUID,
    page: int = Query(1, ge=1),
    page_size: int = Query(50, ge=1, le=200),
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(get_current_user)
):
    """Retrieve paginated catalog of API endpoints discovered during analysis."""
    items, total = await analyzer_service.get_analysis_endpoints(
        db, project_id, current_user, page=page, page_size=page_size
    )
    return EndpointCatalogResponse(
        items=[DiscoveredEndpointResponse.model_validate(ep) for ep in items],
        total=total,
        page=page,
        page_size=page_size
    )


@router.get("/{project_id}/graph", response_model=KnowledgeGraphResponse)
async def get_project_knowledge_graph(
    project_id: uuid.UUID,
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(get_current_user)
):
    """Retrieve Project Knowledge Graph (nodes and edges) for a project."""
    graph_dict = await analyzer_service.get_analysis_graph(db, project_id, current_user)
    nodes = []
    for n in graph_dict.get("nodes", []):
        if isinstance(n, dict):
            nodes.append(KnowledgeGraphNode(
                id=str(n.get("id", "")),
                label=str(n.get("label", n.get("id", ""))),
                type=str(n.get("type", "UNKNOWN")),
                properties=n.get("properties") if isinstance(n.get("properties"), dict) else {}
            ))
    edges = []
    for e in graph_dict.get("edges", []):
        if isinstance(e, dict):
            rel = str(e.get("relationship") or e.get("type") or "RELATED_TO")
            edges.append(KnowledgeGraphEdge(
                source=str(e.get("source", "")),
                target=str(e.get("target", "")),
                type=str(e.get("type") or rel),
                relationship=rel,
                confidence=float(e.get("confidence", 1.0)),
                properties=e.get("properties") if isinstance(e.get("properties"), dict) else {}
            ))
    return KnowledgeGraphResponse(nodes=nodes, edges=edges)


@router.get("/{project_id}/functions", response_model=FunctionCatalogResponse)
async def list_discovered_functions(
    project_id: uuid.UUID,
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(get_current_user)
):
    """Retrieve catalog of callable functions discovered during AST analysis."""
    func_dicts = await analyzer_service.get_analysis_functions(db, project_id, current_user)
    items = [DiscoveredFunctionResponse.model_validate(f) for f in func_dicts]
    return FunctionCatalogResponse(items=items, total=len(items))


@router.post("/{project_id}/unit-tests/run", response_model=UnitTestRunResponse)
async def run_unit_tests(
    project_id: uuid.UUID,
    db: AsyncSession = Depends(get_db),
    current_user: User = require_roles([UserRole.ADMIN, UserRole.TESTER]),
    _proj: Project = require_project_access(allowed_roles=[UserRole.ADMIN, UserRole.TESTER]),
):
    """Execute synthesized unit test suite for the project in sandbox."""
    res = await analyzer_service.run_project_unit_tests(db, project_id, current_user)
    return UnitTestRunResponse.model_validate(res)
