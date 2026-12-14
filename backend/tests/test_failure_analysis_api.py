"""
API integration unit tests for Phase 6 Failure Analysis & Defects REST API endpoints.
"""

import pytest
from httpx import AsyncClient


@pytest.mark.asyncio
async def test_failure_analysis_api_unauthorized(client: AsyncClient):
    # 1. Unauthenticated GET defects should return 401 Unauthorized
    dummy_project_id = "00000000-0000-0000-0000-000000000001"
    res = await client.get(f"/api/v1/projects/{dummy_project_id}/defects")
    assert res.status_code == 401


@pytest.mark.asyncio
async def test_failure_analysis_api_health(client: AsyncClient):
    res = await client.get("/api/v1/health")
    assert res.status_code == 200
