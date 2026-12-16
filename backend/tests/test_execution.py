import os
import pytest
import uuid
from contextlib import asynccontextmanager
from httpx import AsyncClient
from app.models.domain import DiscoveredEndpoint, ProjectAnalysis
from app.services.sandbox_server_service import SandboxServerService
from app.tasks.execution_tasks import execute_test_run_pipeline
from sqlalchemy import select


@pytest.mark.asyncio
async def test_full_execution_engine_flow(client: AsyncClient, dev_headers: dict, db_session):
    # 1. Create project
    create_payload = {
        "name": "TargetAppTestProject",
        "description": "Integration testing execution engine flow",
        "repository_url": "https://github.com/anshbhogal/email_smtp",
        "default_branch": "main",
        "language_framework": "PYTHON_FASTAPI"
    }
    create_res = await client.post("/api/v1/projects/", json=create_payload, headers=dev_headers)
    assert create_res.status_code == 201
    project_id = create_res.json()["id"]

    # 2. Trigger static analysis
    analyze_res = await client.post(f"/api/v1/projects/{project_id}/analyze", headers=dev_headers)
    assert analyze_res.status_code == 202
    analysis_id = analyze_res.json()["id"]

    # Seed DiscoveredEndpoint for analysis in db
    ep = DiscoveredEndpoint(
        analysis_id=uuid.UUID(analysis_id),
        method="GET",
        path="/health",
        function_name="health_check",
        parameters=[],
        request_model=None,
        response_model="dict",
        framework="PYTHON_FASTAPI",
        confidence=0.98,
        file_path="main.py",
        line_number=10
    )
    db_session.add(ep)
    await db_session.commit()

    # 3. Generate synthetic test suite
    suite_res = await client.post(
        f"/api/v1/projects/{project_id}/test-suites/generate",
        json={"name": "Integration Suite v1"},
        headers=dev_headers
    )
    assert suite_res.status_code == 201
    suite_data = suite_res.json()
    suite_id = suite_data["id"]
    assert suite_data["project_id"] == project_id
    assert suite_data["total_cases"] > 0

    # 4. List test suites
    suites_list_res = await client.get(f"/api/v1/projects/{project_id}/test-suites", headers=dev_headers)
    assert suites_list_res.status_code == 200
    assert suites_list_res.json()["total"] >= 1

    # Reset singleton client so SANDBOX_RUNNER_URL / Docker DNS is fresh if inside container
    SandboxServerService._client = None

    try:
        # 5a. Start the project's live containerized mock server via sandbox_runner
        port_res = await client.get(f"/api/v1/projects/{project_id}/sandbox/available-port", headers=dev_headers)
        assert port_res.status_code == 200
        chosen_port = port_res.json()["suggested_port"]

        sb_start = await client.post(
            f"/api/v1/projects/{project_id}/sandbox/start",
            json={"port": chosen_port, "mode": "HYBRID"},
            headers=dev_headers,
        )
        assert sb_start.status_code == 200, sb_start.text
        sb_info = sb_start.json()
        assert sb_info["status"] == "RUNNING"
        assert sb_info["port"] == chosen_port

        # 5b. Dispatch test run using use_sandbox_server=True (no user host allowed)
        run_res = await client.post(
            f"/api/v1/projects/{project_id}/test-runs",
            json={
                "suite_id": suite_id,
                "use_sandbox_server": True,
                "health_check_path": "/health",
            },
            headers=dev_headers,
        )
        assert run_res.status_code == 202, run_res.text
        run_data = run_res.json()
        run_id = run_data["id"]
        assert run_data["target_environment"]["environment_type"] == "LOCAL_SANDBOX"

        # 5c. Execute the pipeline end-to-end against the real mock container
        @asynccontextmanager
        async def _reuse_test_db():
            yield db_session

        await execute_test_run_pipeline(run_id, session_factory=_reuse_test_db)

        # 6. Retrieve executed test run details
        run_detail_res = await client.get(f"/api/v1/test-runs/{run_id}", headers=dev_headers)
        assert run_detail_res.status_code == 200
        run_detail = run_detail_res.json()
        assert run_detail["id"] == run_id
        assert run_detail["status"] in ("COMPLETED", "FAILED"), run_detail
        assert run_detail["total_tests"] > 0

        # 7. Retrieve real HTTP execution results against mock container
        results_res = await client.get(f"/api/v1/test-runs/{run_id}/results", headers=dev_headers)
        assert results_res.status_code == 200
        results_payload = results_res.json()
        assert "items" in results_payload and len(results_payload["items"]) > 0
        print("E2E_MOCK_SERVER_RESULTS:", {"run": run_detail["status"], "passed": run_detail["passed_tests"], "total": run_detail["total_tests"], "items": results_payload["items"]})

        # 8. Test cancellation API on a separate pending run
        cancel_run_res = await client.post(
            f"/api/v1/projects/{project_id}/test-runs",
            json={"suite_id": suite_id, "use_sandbox_server": True, "health_check_path": "/health"},
            headers=dev_headers,
        )
        assert cancel_run_res.status_code == 202
        cancel_res = await client.post(f"/api/v1/test-runs/{cancel_run_res.json()['id']}/cancel", headers=dev_headers)
        assert cancel_res.status_code == 200
    finally:
        await client.post(f"/api/v1/projects/{project_id}/sandbox/stop", headers=dev_headers)
