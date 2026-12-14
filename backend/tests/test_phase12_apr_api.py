"""
ASTRA Backend - Integration Tests for Phase 12 Automated Program Repair REST API
"""

import uuid
import pytest
from httpx import AsyncClient
from sqlalchemy.ext.asyncio import AsyncSession

from app.models.canonical import G2Defect, Workspace
from app.models.domain import Project, LanguageFramework, User


@pytest.mark.asyncio
async def test_trigger_repair_for_defect(client: AsyncClient, db_session: AsyncSession, dev_user: User, dev_headers: dict, tmp_path, monkeypatch):
    import subprocess
    from app.api.v1 import repair as repair_api
    # 1. Setup workspace & project & defect
    workspace = Workspace(
        id=uuid.uuid4(),
        name="Test WS",
        slug="test-ws",
        plan_tier="ENTERPRISE",
        settings={},
    )
    db_session.add(workspace)

    project = Project(
        id=uuid.uuid4(),
        owner_id=dev_user.id,
        workspace_id=workspace.id,
        name="Test API",
        language_framework=LanguageFramework.PYTHON_FASTAPI,
        repository_url="https://github.com/example/api",
    )
    db_session.add(project)

    defect = G2Defect(
        id=uuid.uuid4(),
        project_id=project.id,
        defect_key="DEF-101",
        title="NoneType dereference in user settings",
        description="AttributeError in app/services/user_service.py",
        severity="MAJOR",
        priority="P1",
        status="NEW",
    )
    db_session.add(defect)
    await db_session.commit()

    repo_dir = tmp_path / str(project.id)
    (repo_dir / "app" / "services").mkdir(parents=True, exist_ok=True)
    (repo_dir / "tests").mkdir(parents=True, exist_ok=True)
    (repo_dir / "app" / "services" / "user_service.py").write_text(
        "\n\ndef get_settings(item):\n    return item.value\n",
        encoding="utf-8",
    )
    (repo_dir / "tests" / "test_user_service.py").write_text(
        "from types import SimpleNamespace\n"
        "from app.services.user_service import get_settings\n\n"
        "def test_get_settings():\n"
        "    assert get_settings(None) is None\n"
        "    assert get_settings(SimpleNamespace(value=42)) == 42\n",
        encoding="utf-8",
    )
    subprocess.run(["git", "init"], cwd=repo_dir, check=True, capture_output=True)
    subprocess.run(["git", "config", "user.email", "t@astra.local"], cwd=repo_dir, check=True, capture_output=True)
    subprocess.run(["git", "config", "user.name", "ASTRA Test"], cwd=repo_dir, check=True, capture_output=True)
    subprocess.run(["git", "add", "-A"], cwd=repo_dir, check=True, capture_output=True)
    subprocess.run(["git", "commit", "-m", "init"], cwd=repo_dir, check=True, capture_output=True)
    monkeypatch.setattr(repair_api, "SCRATCH_BASE_DIR", tmp_path)

    # 2. Trigger repair job
    res = await client.post(f"/api/v1/repair/defects/{defect.id}/trigger", headers=dev_headers)
    assert res.status_code == 201
    data = res.json()
    assert data["defect_id"] == str(defect.id)
    assert data["status"] in ("COMPLETED", "LOCALIZING")
    job_id = data["id"]

    # 3. Fetch candidates
    c_res = await client.get(f"/api/v1/repair/defects/{defect.id}/candidates", headers=dev_headers)
    assert c_res.status_code == 200
    candidates = c_res.json()
    assert len(candidates) >= 1
    selected_cand = candidates[0]
    assert selected_cand["mutator_type"] == "NULL_SAFETY_GUARD_MUTATOR"
    assert selected_cand["status"] == "VERIFIED"

    # 4. Authorize PR (Human Approval Gate)
    auth_res = await client.post(
        f"/api/v1/repair/candidates/{selected_cand['id']}/authorize-pr",
        headers=dev_headers,
        json={"reviewer_comment": "LGTM, verified via Zero-Observed-Regression Gate."},
    )
    assert auth_res.status_code == 200
    pr_data = auth_res.json()
    assert pr_data["pr_status"] in ("OPEN", "LOCAL_COMMITTED")
    assert not pr_data["commit_sha"].startswith("c0ffee")

    # 5. Closed-Loop Post-Merge Webhook
    # Update PR record with a known github_pr_number to test webhook correlation
    import hmac
    import hashlib
    import json
    from app.core.config import settings
    from app.models.canonical import G2RepairPullRequest
    from sqlalchemy import select
    pr_q = await db_session.execute(select(G2RepairPullRequest).where(G2RepairPullRequest.id == uuid.UUID(pr_data["id"])))
    pr_rec = pr_q.scalar_one()
    pr_rec.github_pr_number = 101
    await db_session.commit()

    hook_payload = {"pull_request": {"number": 101, "merged": True}, "nonce": uuid.uuid4().hex}
    raw_hook_body = json.dumps(hook_payload).encode("utf-8")
    hook_sig = "sha256=" + hmac.new(settings.GITHUB_WEBHOOK_SECRET.encode("utf-8"), msg=raw_hook_body, digestmod=hashlib.sha256).hexdigest()

    hook_res = await client.post(
        "/api/v1/repair/webhooks/github/pr-merged",
        content=raw_hook_body,
        headers={
            "X-Hub-Signature-256": hook_sig,
            "X-GitHub-Delivery": f"phase12-{uuid.uuid4().hex}",
            "Content-Type": "application/json",
        },
    )
    assert hook_res.status_code == 200
    hook_data = hook_res.json()
    assert hook_data["status"] == "verified_and_closed"
    assert hook_data["defect_id"] == str(defect.id)
