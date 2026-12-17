import pytest
from httpx import AsyncClient


@pytest.mark.asyncio
async def test_health_check_endpoint(client: AsyncClient):
    response = await client.get("/health")
    assert response.status_code == 200
    data = response.json()
    assert data["status"] == "healthy"
    assert data["service"] == "ASTRA"
    assert "version" in data
    assert "timestamp" in data


@pytest.mark.asyncio
async def test_readiness_check_endpoint(client: AsyncClient):
    response = await client.get("/health/ready")
    assert response.status_code == 200
    data = response.json()
    assert data["status"] == "ready"
    assert data["dependencies"]["database"] == "online"
    assert data["dependencies"]["redis"] == "online"


@pytest.mark.asyncio
async def test_readiness_check_returns_503_when_redis_offline(client: AsyncClient):
    from unittest.mock import patch

    with patch("app.main.aioredis.from_url", side_effect=ConnectionError("redis down")):
        response = await client.get("/health/ready")
    assert response.status_code == 503
    data = response.json()
    assert data["status"] == "not_ready"
    assert data["dependencies"]["redis"] == "offline"
