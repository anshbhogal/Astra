import shutil
import uuid
from pathlib import Path
import pytest
from httpx import AsyncClient
from sqlalchemy.ext.asyncio import AsyncSession

from app.models.domain import Project, LanguageFramework, User


@pytest.mark.asyncio
async def test_code_studio_editor_flow(
    client: AsyncClient,
    db_session: AsyncSession,
    admin_user: User,
    admin_headers: dict,
):
    project = Project(
        id=uuid.uuid4(),
        owner_id=admin_user.id,
        name=f"Code Studio Proj {uuid.uuid4().hex[:6]}",
        language_framework=LanguageFramework.PYTHON_FASTAPI,
        repository_url="https://invalid.astra.local/offline/code-studio.git",
    )
    db_session.add(project)
    await db_session.commit()
    project_id = str(project.id)
    scratch_ws = Path(f"/app/scratch/{project_id}")

    try:
        # 1. Verify project visible in test DB
        projects_res = await client.get("/api/v1/projects/", headers=admin_headers)
        assert projects_res.status_code == 200
        assert any(p["id"] == project_id for p in projects_res.json()["items"])

        # 2. Fetch file tree (scaffolds workspace under /app/scratch/{project_id})
        tree_res = await client.get(f"/api/v1/projects/{project_id}/code/tree", headers=admin_headers)
        assert tree_res.status_code == 200
        data = tree_res.json()
        assert "tree" in data
        assert isinstance(data["tree"], list)

        # 3. Create a test file
        create_res = await client.post(f"/api/v1/projects/{project_id}/code/file", json={
            "path": "test_sample.py",
            "content": "def test_math():\n    assert 1 + 1 == 2\n",
            "is_directory": False
        }, headers=admin_headers)
        assert create_res.status_code == 201

        # 4. Read file
        read_res = await client.get(f"/api/v1/projects/{project_id}/code/file?path=test_sample.py", headers=admin_headers)
        assert read_res.status_code == 200
        assert "assert 1 + 1 == 2" in read_res.json()["content"]
        assert read_res.json()["language"] == "python"

        # 5. Save modified file
        save_res = await client.put(f"/api/v1/projects/{project_id}/code/file", json={
            "path": "test_sample.py",
            "content": "def test_math():\n    assert 2 + 2 == 4\n"
        }, headers=admin_headers)
        assert save_res.status_code == 200
        assert save_res.json()["status"] == "SAVED"

        # 6. Execute test runner from IDE
        run_res = await client.post(f"/api/v1/projects/{project_id}/code/run-tests", headers=admin_headers)
        assert run_res.status_code == 200
        assert "output" in run_res.json()

        # 7. Fetch defects for IDE triage sidebar
        defects_res = await client.get(f"/api/v1/projects/{project_id}/code/defects", headers=admin_headers)
        assert defects_res.status_code == 200
        assert isinstance(defects_res.json(), list)

        # 8. Clean up created file
        del_res = await client.delete(f"/api/v1/projects/{project_id}/code/file?path=test_sample.py", headers=admin_headers)
        assert del_res.status_code == 200
    finally:
        if scratch_ws.exists():
            shutil.rmtree(scratch_ws, ignore_errors=True)
