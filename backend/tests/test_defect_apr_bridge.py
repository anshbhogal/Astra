"""Tests for Phase 2 Task P2-3: Dual Schema Bridge (FailureAnalysis to G2Defect APR)."""

import uuid
import pytest
from httpx import AsyncClient
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy import select

from app.models.canonical import Workspace, G2Defect
from app.models.domain import Project, LanguageFramework, User, FailureAnalysisModel


def _init_project_git_repo(base_dir, project_id, files: dict[str, str]):
    import subprocess
    repo_dir = base_dir / str(project_id)
    for rel, content in files.items():
        p = repo_dir / rel
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text(content, encoding="utf-8")
    subprocess.run(["git", "init"], cwd=repo_dir, check=True, capture_output=True)
    subprocess.run(["git", "config", "user.email", "t@astra.local"], cwd=repo_dir, check=True, capture_output=True)
    subprocess.run(["git", "config", "user.name", "ASTRA Test"], cwd=repo_dir, check=True, capture_output=True)
    subprocess.run(["git", "add", "-A"], cwd=repo_dir, check=True, capture_output=True)
    subprocess.run(["git", "commit", "-m", "init"], cwd=repo_dir, check=True, capture_output=True)


@pytest.mark.asyncio
async def test_failure_analysis_defect_can_trigger_program_repair(
    client: AsyncClient,
    db_session: AsyncSession,
    dev_user: User,
    dev_headers: dict,
    tmp_path,
    monkeypatch,
):
    """Defects discovered in FailureAnalysisModel must be repairable via APR without returning 404."""
    from app.api.v1 import repair as repair_api
    # 1. Setup Workspace & Project
    ws = Workspace(
        id=uuid.uuid4(),
        name="Bridge WS",
        slug="bridge-ws",
        plan_tier="ENTERPRISE",
        settings={}
    )
    db_session.add(ws)

    project = Project(
        id=uuid.uuid4(),
        owner_id=dev_user.id,
        workspace_id=ws.id,
        name="Bridge Target Project",
        language_framework=LanguageFramework.PYTHON_FASTAPI,
        repository_url="https://github.com/example/bridge-api"
    )
    db_session.add(project)

    # 2. Insert defect strictly as FailureAnalysisModel (Phase 6 defect detection)
    fa_defect = FailureAnalysisModel(
        id=uuid.uuid4(),
        project_id=project.id,
        run_id=None,
        test_result_id="tr-test-1",
        test_case_id="tests/test_user_service.py::test_get_user_profile",
        endpoint_id="ep-1",
        category="APPLICATION_BUG",
        summary="AttributeError: 'NoneType' object has no attribute 'get'",
        error_message="NoneType error in service layer",
        exception_type="AttributeError",
        failing_file="app/services/user_service.py",
        failing_line=42,
        failing_function="get_user_profile",
        fingerprint="fa_fp_1234567890",
        classification_confidence=0.95,
        attribution_confidence=0.90,
        root_cause_confidence=0.88,
        status="OPEN"
    )
    db_session.add(fa_defect)
    await db_session.commit()

    _init_project_git_repo(tmp_path, project.id, {
        "app/services/user_service.py": ("\n" * 40) + "def get_user_profile(user):\n    return user.value\n",
        "tests/test_user_service.py": (
            "from types import SimpleNamespace\n"
            "from app.services.user_service import get_user_profile\n\n"
            "def test_get_user_profile():\n"
            "    assert get_user_profile(None) is None\n"
            "    assert get_user_profile(SimpleNamespace(value='ok')) == 'ok'\n"
        ),
    })
    monkeypatch.setattr(repair_api, "SCRATCH_BASE_DIR", tmp_path)

    # Verify G2Defect does not yet have this defect
    res = await db_session.execute(select(G2Defect).where(G2Defect.id == fa_defect.id))
    assert res.scalar_one_or_none() is None

    # 3. Trigger APR for this defect using its FailureAnalysis id
    trigger_res = await client.post(
        f"/api/v1/repair/defects/{fa_defect.id}/trigger",
        headers=dev_headers
    )

    # Must succeed with 201 Created instead of 404 Not Found
    assert trigger_res.status_code == 201, f"Expected 201, got {trigger_res.status_code}: {trigger_res.text}"
    job_data = trigger_res.json()
    assert job_data["defect_id"] == str(fa_defect.id)
    assert job_data["status"] in ("COMPLETED", "LOCALIZING")

    # Verify G2Defect was mirrored / bridged
    bridged_res = await db_session.execute(select(G2Defect).where(G2Defect.id == fa_defect.id))
    bridged_defect = bridged_res.scalar_one_or_none()
    assert bridged_defect is not None
    assert bridged_defect.project_id == project.id
    assert "user_service.py" in bridged_defect.description


@pytest.mark.asyncio
async def test_authorize_candidate_pr_produces_honest_commit(
    client: AsyncClient,
    db_session: AsyncSession,
    dev_user: User,
    dev_headers: dict,
    tmp_path,
    monkeypatch,
):
    """Verifies that authorizing a repair candidate generates an honest commit SHA without c0ffee or fake PRs."""
    from app.api.v1 import repair as repair_api
    # 1. Setup Workspace & Project
    ws = Workspace(
        id=uuid.uuid4(),
        name="PR WS",
        slug="pr-ws",
        plan_tier="ENTERPRISE",
        settings={}
    )
    db_session.add(ws)

    project = Project(
        id=uuid.uuid4(),
        owner_id=dev_user.id,
        workspace_id=ws.id,
        name="PR Target Project",
        language_framework=LanguageFramework.PYTHON_FASTAPI,
        repository_url="https://github.com/example/pr-api"
    )
    db_session.add(project)

    # 2. Insert G2Defect
    defect = G2Defect(
        id=uuid.uuid4(),
        project_id=project.id,
        defect_key="DEF-HONEST-01",
        title="Zero division error in order calculator",
        description="ZeroDivisionError\nLocation: app/calc.py:10 in divide",
        severity="MAJOR",
        priority="P2",
        status="NEW",
        fingerprint="fp_honest_123456",
        source="AUTOMATED_ANALYSIS",
        actor_type="SYSTEM",
    )
    db_session.add(defect)
    db_session.add(
        FailureAnalysisModel(
            id=defect.id,
            project_id=project.id,
            test_result_id="tr-honest-01",
            test_case_id="tests/test_calc.py::test_divide",
            category="APPLICATION_BUG",
            summary="Zero division error in order calculator",
            error_message="ZeroDivisionError: division by zero",
            exception_type="ZeroDivisionError",
            failing_file="app/calc.py",
            failing_line=10,
            failing_function="divide",
            fingerprint="fp_honest_123456",
            status="OPEN",
        )
    )
    await db_session.commit()

    _init_project_git_repo(tmp_path, project.id, {
        "app/calc.py": ("\n" * 8) + "def divide(a, b):\n    return a / b\n",
        "tests/test_calc.py": (
            "from app.calc import divide\n\n"
            "def test_divide():\n"
            "    assert divide(4, 0) == 0\n"
            "    assert divide(8, 2) == 4\n"
        ),
    })
    monkeypatch.setattr(repair_api, "SCRATCH_BASE_DIR", tmp_path)

    # 3. Trigger repair to generate candidates
    trigger_res = await client.post(
        f"/api/v1/repair/defects/{defect.id}/trigger",
        headers=dev_headers
    )
    assert trigger_res.status_code == 201

    # 4. Fetch candidate
    cands_res = await client.get(
        f"/api/v1/repair/defects/{defect.id}/candidates",
        headers=dev_headers
    )
    assert cands_res.status_code == 200
    candidates = cands_res.json()
    assert len(candidates) >= 1
    candidate_id = candidates[0]["id"]

    # 5. Authorize PR
    auth_res = await client.post(
        f"/api/v1/repair/candidates/{candidate_id}/authorize-pr",
        headers=dev_headers,
        json={"reviewer_comment": "Approved by senior developer."}
    )
    assert auth_res.status_code == 200
    pr_data = auth_res.json()

    # Verify commit SHA is genuine 40-character SHA and NOT fabricated 'c0ffee'
    commit_sha = pr_data["commit_sha"]
    assert len(commit_sha) == 40
    assert not commit_sha.startswith("c0ffee")

    # In unconfigured GitHub mode, PR number and URL must be None (no fake abs(hash) numbers)
    assert pr_data["github_pr_number"] is None
    assert pr_data["github_pr_url"] is None
    assert pr_data["pr_status"] == "LOCAL_COMMITTED"

