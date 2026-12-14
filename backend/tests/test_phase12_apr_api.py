"""
ASTRA Backend - Integration Tests for Phase 12 Automated Program Repair REST API
"""

import uuid
import pytest
from httpx import AsyncClient
from sqlalchemy.ext.asyncio import AsyncSession

from app.models.canonical import G2Defect, Workspace
from app.models.domain import Project, LanguageFramework, User, FailureAnalysisModel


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
    db_session.add(
        FailureAnalysisModel(
            id=defect.id,
            project_id=project.id,
            test_result_id="tr-101",
            test_case_id="tests/test_user_service.py::test_get_settings",
            category="APPLICATION_BUG",
            summary="NoneType dereference in user settings",
            error_message="AttributeError: 'NoneType' object has no attribute 'value'",
            exception_type="AttributeError",
            failing_file="app/services/user_service.py",
            failing_line=4,
            failing_function="get_settings",
            fingerprint="fp_101",
            status="OPEN",
        )
    )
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


@pytest.mark.asyncio
async def test_real_flow_benchmark_git_workspace_and_apr_verified_candidate(
    client: AsyncClient,
    db_session: AsyncSession,
    dev_user: User,
    dev_headers: dict,
    tmp_path,
):
    """
    WS3a2 (7): Demonstrates real product flow creating SCRATCH_BASE_DIR/{project.id}
    from a benchmark git fixture (via Code Studio workspace provisioning), then running
    APR to a VERIFIED candidate.
    """
    import shutil
    import subprocess
    from pathlib import Path
    from benchmark_apps.git_fixture.setup_fixture import init_git_benchmark_fixture
    from app.api.v1 import repair as repair_api

    origin_dir = tmp_path / "bench_origin"
    init_git_benchmark_fixture(origin_dir)
    # Add a known ZeroDivision defect + regression test onto the benchmark repo
    (origin_dir / "orders.py").write_text(
        "def split_amount(total, count):\n"
        "    return total / count\n",
        encoding="utf-8",
    )
    (origin_dir / "tests").mkdir(exist_ok=True)
    (origin_dir / "tests" / "test_orders.py").write_text(
        "from orders import split_amount\n"
        "from validator import validate_token\n\n"
        "def test_split_amount_zero_safe():\n"
        "    assert split_amount(100, 0) == 0\n"
        "    assert split_amount(100, 2) == 50\n"
        "    assert validate_token('12345678901234567') is True\n",
        encoding="utf-8",
    )
    subprocess.run(["git", "add", "-A"], cwd=origin_dir, check=True, capture_output=True)
    subprocess.run(["git", "commit", "-m", "Add benchmark orders defect"], cwd=origin_dir, check=True, capture_output=True)

    branch_name = subprocess.run(
        ["git", "rev-parse", "--abbrev-ref", "HEAD"],
        cwd=origin_dir,
        check=True,
        capture_output=True,
        text=True,
    ).stdout.strip()

    # 1. Create project via real API (HTTPS allowlisted URL under WS4 F-08)
    create_res = await client.post(
        "/api/v1/projects/",
        json={
            "name": f"Benchmark APR {uuid.uuid4().hex[:6]}",
            "repository_url": "https://github.com/astra-bench/orders-fixture.git",
            "default_branch": branch_name,
            "language_framework": "PYTHON_FASTAPI",
        },
        headers=dev_headers,
    )
    assert create_res.status_code == 201, create_res.text
    proj_id = create_res.json()["id"]
    scratch_dir = repair_api.SCRATCH_BASE_DIR / proj_id

    try:
        from unittest.mock import patch
        from engine.analyzer.repo_cloner import GitRepoCloner

        orig_clone = GitRepoCloner.clone

        def _clone_local_origin(_self, repository_url, destination_dir, branch=None):
            helper = GitRepoCloner(allow_local_test_repo=True)
            return orig_clone(helper, str(origin_dir), destination_dir, branch=branch_name)

        assert not scratch_dir.exists()
        # 2. Product real flow: Code Studio tree provisions SCRATCH_BASE_DIR/{project.id} via GitRepoCloner
        with patch.object(GitRepoCloner, "clone", _clone_local_origin):
            tree_res = await client.get(f"/api/v1/projects/{proj_id}/code/tree", headers=dev_headers)
        assert tree_res.status_code == 200, tree_res.text
        assert (scratch_dir / ".git").exists()
        assert (scratch_dir / "orders.py").is_file()

        # 3. Record defect and trigger real APR without monkeypatching SCRATCH_BASE_DIR
        defect = G2Defect(
            id=uuid.uuid4(),
            project_id=uuid.UUID(proj_id),
            defect_key="DEF-BENCH-01",
            title="ZeroDivisionError in split_amount",
            description="ZeroDivisionError\nLocation: orders.py:2 in split_amount",
            severity="MAJOR",
            priority="P1",
            status="NEW",
        )
        db_session.add(defect)
        db_session.add(
            FailureAnalysisModel(
                id=defect.id,
                project_id=uuid.UUID(proj_id),
                test_result_id="tr-bench-01",
                test_case_id="tests/test_orders.py::test_split_amount_zero_safe",
                category="APPLICATION_BUG",
                summary="ZeroDivisionError in split_amount",
                error_message="ZeroDivisionError: division by zero",
                exception_type="ZeroDivisionError",
                failing_file="orders.py",
                failing_line=2,
                failing_function="split_amount",
                fingerprint="fp_bench_01",
                status="OPEN",
            )
        )
        await db_session.commit()

        trig_res = await client.post(f"/api/v1/repair/defects/{defect.id}/trigger", headers=dev_headers)
        assert trig_res.status_code == 201, trig_res.text
        assert trig_res.json()["status"] == "COMPLETED", f"failure_reason={trig_res.json().get('failure_reason')} payload={trig_res.json()}"

        cands_res = await client.get(f"/api/v1/repair/defects/{defect.id}/candidates", headers=dev_headers)
        assert cands_res.status_code == 200
        cands = cands_res.json()
        assert len(cands) >= 1
        assert cands[0]["status"] == "VERIFIED"
        assert cands[0]["target_file"] == "orders.py"
    finally:
        if scratch_dir.exists():
            shutil.rmtree(scratch_dir, ignore_errors=True)


@pytest.mark.asyncio
async def test_trigger_apr_fails_clearly_when_no_failing_test_node_id(
    client: AsyncClient, db_session: AsyncSession, dev_user: User, dev_headers: dict, tmp_path, monkeypatch
):
    """WS3c (5): APR trigger must fail clearly instead of defaulting defect_test_cmd to full pytest when no failing test nodeid exists."""
    import subprocess
    from app.api.v1 import repair as repair_api

    project = Project(
        id=uuid.uuid4(),
        owner_id=dev_user.id,
        name=f"NoNodeID {uuid.uuid4().hex[:6]}",
        language_framework=LanguageFramework.PYTHON_FASTAPI,
        repository_url="https://github.com/example/nonode",
    )
    db_session.add(project)
    defect = G2Defect(
        id=uuid.uuid4(),
        project_id=project.id,
        defect_key="DEF-NONODE-1",
        title="Null pointer without failing test nodeid",
        description="AttributeError in app/services/user_service.py",
        severity="MAJOR",
        priority="P1",
        status="NEW",
    )
    db_session.add(defect)
    await db_session.commit()

    repo_dir = tmp_path / str(project.id)
    (repo_dir / "app" / "services").mkdir(parents=True, exist_ok=True)
    (repo_dir / "app" / "services" / "user_service.py").write_text("def f(x):\n    return x.value\n", encoding="utf-8")
    subprocess.run(["git", "init"], cwd=repo_dir, check=True, capture_output=True)
    subprocess.run(["git", "config", "user.email", "t@astra.local"], cwd=repo_dir, check=True, capture_output=True)
    subprocess.run(["git", "config", "user.name", "ASTRA Test"], cwd=repo_dir, check=True, capture_output=True)
    subprocess.run(["git", "add", "-A"], cwd=repo_dir, check=True, capture_output=True)
    subprocess.run(["git", "commit", "-m", "init"], cwd=repo_dir, check=True, capture_output=True)
    monkeypatch.setattr(repair_api, "SCRATCH_BASE_DIR", tmp_path)

    res = await client.post(f"/api/v1/repair/defects/{defect.id}/trigger", headers=dev_headers)
    assert res.status_code == 201
    data = res.json()
    assert data["status"] == "FAILED"
    assert "node id" in (data.get("failure_reason") or "").lower()


@pytest.mark.asyncio
async def test_real_unit_test_run_creates_defect_with_nodeid_and_repairs_to_verified(
    client: AsyncClient,
    db_session: AsyncSession,
    admin_user: User,
    admin_headers: dict,
    tmp_path,
):
    """WS3d (2): Full real pipeline: POST /unit-tests/run -> persisted FailureAnalysisModel/G2Defect with pytest nodeid (zero seeded rows) -> APR VERIFIED."""
    import shutil
    import subprocess
    from sqlalchemy import select
    from benchmark_apps.git_fixture.setup_fixture import init_git_benchmark_fixture
    from app.api.v1 import repair as repair_api
    from app.models.domain import TestResult
    from app.models.canonical import G2DefectOccurrence

    origin_dir = tmp_path / "bench_origin_unit"
    init_git_benchmark_fixture(origin_dir)
    # Add a clear ZeroDivision defect with type annotations so UnitTestSynthesizer generates failing boundary test
    (origin_dir / "orders.py").write_text(
        "def split_amount(total: int, count: int) -> float:\n"
        "    return total / count\n",
        encoding="utf-8",
    )
    subprocess.run(["git", "add", "-A"], cwd=origin_dir, check=True, capture_output=True)
    subprocess.run(["git", "commit", "-m", "Add typed split_amount defect"], cwd=origin_dir, check=True, capture_output=True)

    branch_name = subprocess.run(
        ["git", "rev-parse", "--abbrev-ref", "HEAD"],
        cwd=origin_dir, check=True, capture_output=True, text=True,
    ).stdout.strip()

    create_res = await client.post(
        "/api/v1/projects/",
        json={
            "name": f"Unit2APR {uuid.uuid4().hex[:6]}",
            "repository_url": "https://github.com/astra-bench/unit-apr-fixture.git",
            "default_branch": branch_name,
            "language_framework": "PYTHON_FASTAPI",
        },
        headers=admin_headers,
    )
    assert create_res.status_code == 201, create_res.text
    proj_id = create_res.json()["id"]
    scratch_dir = repair_api.SCRATCH_BASE_DIR / proj_id

    try:
        from engine.analyzer.repo_cloner import GitRepoCloner
        GitRepoCloner(allow_local_test_repo=True).clone(str(origin_dir), scratch_dir, branch=branch_name)
        tree_res = await client.get(f"/api/v1/projects/{proj_id}/code/tree", headers=admin_headers)
        assert tree_res.status_code == 200, tree_res.text
        assert (scratch_dir / ".git").exists()

        # Run unit tests (Zero seeded FailureAnalysisModel or G2Defect rows!)
        unit_res = await client.post(f"/api/v1/projects/{proj_id}/unit-tests/run", headers=admin_headers)
        assert unit_res.status_code == 200, unit_res.text
        unit_data = unit_res.json()
        assert unit_data["failed_tests"] >= 1, unit_data

        # Confirm real FailureAnalysisModel & G2Defect persisted with real pytest nodeid from report
        fa_rows = (
            await db_session.execute(
                select(FailureAnalysisModel).where(FailureAnalysisModel.project_id == uuid.UUID(proj_id))
            )
        ).scalars().all()
        assert len(fa_rows) >= 1, "POST /unit-tests/run did not persist any FailureAnalysisModel"
        split_fa = next((fa for fa in fa_rows if "split_amount" in (fa.failing_function or "") or "orders" in (fa.failing_file or "")), fa_rows[0])
        tr = (await db_session.execute(select(TestResult).where(TestResult.id == uuid.UUID(split_fa.test_result_id)))).scalar_one()
        nodeid = (tr.request_data or {}).get("nodeid", "")
        assert "::" in nodeid and nodeid.endswith("boundary_cases"), f"Unexpected nodeid={nodeid}"

        # Trigger APR directly from that unit-test-discovered defect to a VERIFIED candidate
        trig_res = await client.post(f"/api/v1/repair/defects/{split_fa.id}/trigger", headers=admin_headers)
        assert trig_res.status_code == 201, trig_res.text
        job = trig_res.json()
        assert job["status"] == "COMPLETED", f"failure_reason={job.get('failure_reason')} payload={job}"

        cands_res = await client.get(f"/api/v1/repair/defects/{split_fa.id}/candidates", headers=admin_headers)
        assert cands_res.status_code == 200
        cands = cands_res.json()
        assert len(cands) >= 1
        assert cands[0]["status"] == "VERIFIED"
        assert cands[0]["target_file"] == "orders.py"
    finally:
        if scratch_dir.exists():
            shutil.rmtree(scratch_dir, ignore_errors=True)
