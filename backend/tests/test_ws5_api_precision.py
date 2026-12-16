"""Backend API precision tests for WS5 (UnitTestRunResponse coverage/pass_rate + skip reporting)."""

import shutil
import uuid
from pathlib import Path

import pytest


@pytest.mark.asyncio
async def test_ws5_unit_tests_run_exposes_real_coverage_pass_rate_and_skips(
    client, db_session, admin_headers, admin_user
):
    from app.models.domain import Project

    proj = Project(
        name=f"WS5Cov_{uuid.uuid4().hex[:6]}",
        owner_id=admin_user.id,
        repository_url="https://github.com/example/ws5-cov",
        language_framework="PYTHON_FASTAPI",
    )
    db_session.add(proj)
    await db_session.commit()

    ws_dir = Path(f"/app/scratch/{proj.id}")
    ws_dir.mkdir(parents=True, exist_ok=True)
    (ws_dir / "service.py").write_text(
        "class UnknownDep:\n"
        "    pass\n\n"
        "def add(a: int, b: int) -> int:\n"
        "    if a > 9999:\n"
        "        return a + b + 1\n"
        "    return a + b\n\n"
        "def skipped_fn(dep: UnknownDep) -> int:\n"
        "    return 1\n",
        encoding="utf-8",
    )

    try:
        resp = await client.post(f"/api/v1/projects/{proj.id}/unit-tests/run", headers=admin_headers)
        assert resp.status_code == 200, resp.text
        data = resp.json()

        assert "coverage_percent" not in data
        assert data["pass_rate"] == pytest.approx(100.0)
        assert data["line_coverage_percent"] is not None
        assert 0.0 < data["line_coverage_percent"] < 100.0
        assert data["skipped_generation_count"] >= 1
        assert any("skipped_fn" in item["function"] for item in data["skipped_generation_reasons"])
    finally:
        shutil.rmtree(ws_dir, ignore_errors=True)
