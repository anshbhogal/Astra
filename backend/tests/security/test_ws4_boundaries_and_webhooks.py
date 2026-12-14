"""WS4 permanent security tests: F-08 Project repo URLs, F-09 Code Studio path/git hardening, F-21 per-project webhooks."""

import hashlib
import hmac
import json
import os
import uuid
from pathlib import Path
from unittest.mock import patch

import pytest
from fastapi import HTTPException
from httpx import AsyncClient
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.api.v1.code_editor import safe_resolve
from app.core.config import Settings, settings
from app.models.canonical import G2Defect, G2RepairCandidate, G2RepairJob, G2RepairPullRequest
from app.models.domain import LanguageFramework, Project, ProjectAnalysis, AnalysisStatus, User, UserRole, WebhookEventModel
from app.core.security import get_password_hash


def _sign(body: bytes, secret: str) -> str:
    return "sha256=" + hmac.new(secret.encode("utf-8"), body, hashlib.sha256).hexdigest()


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "bad_url",
    [
        "file:///etc/passwd",
        "/tmp/local_repo",
        "git@github.com:org/repo.git",
        "ssh://git@github.com/org/repo.git",
        "git://github.com/org/repo.git",
        "ext::sh -c 'id'",
        "https://alice:secret@github.com/org/repo.git",
        "https://evil-custom.example.com/org/repo.git",
    ],
)
async def test_project_create_and_update_reject_unsafe_repo_urls(
    client: AsyncClient,
    admin_headers: dict,
    bad_url: str,
):
    res = await client.post(
        "/api/v1/projects/",
        json={
            "name": f"BadURL {uuid.uuid4().hex[:6]}",
            "repository_url": bad_url,
            "default_branch": "main",
            "language_framework": "PYTHON_FASTAPI",
        },
        headers=admin_headers,
    )
    assert res.status_code == 422, f"{bad_url} unexpectedly accepted: {res.status_code} {res.text}"

    # Create valid project then test ProjectUpdate
    ok_res = await client.post(
        "/api/v1/projects/",
        json={
            "name": f"GoodURL {uuid.uuid4().hex[:6]}",
            "repository_url": "https://github.com/example/valid-repo.git",
            "default_branch": "main",
            "language_framework": "PYTHON_FASTAPI",
        },
        headers=admin_headers,
    )
    assert ok_res.status_code == 201
    pid = ok_res.json()["id"]
    upd_res = await client.put(
        f"/api/v1/projects/{pid}",
        json={"repository_url": bad_url},
        headers=admin_headers,
    )
    assert upd_res.status_code == 422


def test_code_editor_safe_resolve_and_branch_hardening(tmp_path):
    ws = tmp_path / "ws"
    ws.mkdir()
    (ws / ".git" / "hooks").mkdir(parents=True)
    (ws / "src").mkdir()
    (ws / "src" / "ok.py").write_text("x=1\n", encoding="utf-8")

    for forbidden in [
        ".git/hooks/post-checkout",
        ".GIT/config",
        "sub/.git/HEAD",
        ".gitmodules",
        ".gitattributes",
        "a\\b.py",
        "CON",
        "sub/nul.txt",
        "main.py\x00.txt",
    ]:
        with pytest.raises(HTTPException) as exc:
            safe_resolve(ws, forbidden)
        assert exc.value.status_code == 400, f"safe_resolve did not block {forbidden!r}"

    # Symlink component inside non-existent nested file still rejected
    outside = tmp_path / "outside"
    outside.mkdir()
    try:
        (ws / "link_dir").symlink_to(outside)
    except OSError:
        pytest.skip("symlinks unavailable")
    with pytest.raises(HTTPException):
        safe_resolve(ws, "link_dir/new_file.py")


@pytest.mark.asyncio
async def test_code_editor_rejects_malicious_branch_name(
    client: AsyncClient,
    dev_headers: dict,
    dev_user: User,
    db_session: AsyncSession,
):
    proj = Project(
        name=f"BranchSec {uuid.uuid4().hex[:6]}",
        repository_url="https://github.com/example/branch-sec.git",
        default_branch="main",
        language_framework=LanguageFramework.PYTHON_FASTAPI,
        owner_id=dev_user.id,
    )
    db_session.add(proj)
    await db_session.commit()

    for bad_branch in ["-c", "--upload-pack=evil", "feat..main", "bad branch"]:
        r = await client.post(
            f"/api/v1/projects/{proj.id}/code/git/branches",
            json={"branch_name": bad_branch, "create_and_checkout": True},
            headers=dev_headers,
        )
        assert r.status_code in (400, 422), f"Allowed unsafe branch {bad_branch!r}: {r.status_code} {r.text}"


@pytest.mark.asyncio
async def test_per_project_webhook_secret_lifecycle_hmac_and_cross_tenant(
    client: AsyncClient,
    admin_headers: dict,
    dev_user: User,
    dev_headers: dict,
    db_session: AsyncSession,
):
    # 1. Production requires WEBHOOK_ENCRYPTION_KEY
    with pytest.raises(ValueError, match="WEBHOOK_ENCRYPTION_KEY"):
        Settings(
            ENVIRONMENT="production",
            JWT_SECRET="x" * 40,
            GITHUB_WEBHOOK_SECRET="y" * 40,
            SANDBOX_SERVICE_TOKEN="z" * 40,
            DATABASE_URL="postgresql+asyncpg://astra:ProdStrongDbPass!9@postgres:5432/astra",
            ALLOW_GLOBAL_WEBHOOK_SECRET=False,
        )

    # 2. Project creation returns webhook_secret ONCE and stores Fernet ciphertext in DB
    c1 = await client.post(
        "/api/v1/projects/",
        json={
            "name": f"WH Proj A {uuid.uuid4().hex[:6]}",
            "repository_url": "https://github.com/org-a/repo-a.git",
            "default_branch": "main",
            "language_framework": "PYTHON_FASTAPI",
        },
        headers=admin_headers,
    )
    assert c1.status_code == 201, c1.text
    d1 = c1.json()
    secret_a = d1.get("webhook_secret")
    assert secret_a and len(secret_a) >= 24
    pid_a = d1["id"]

    # GET project / list projects must never expose webhook_secret
    g1 = await client.get(f"/api/v1/projects/{pid_a}", headers=admin_headers)
    assert g1.status_code == 200
    assert "webhook_secret" not in g1.json()
    assert "webhook_secret_encrypted" not in g1.json()

    proj_a_row = (await db_session.execute(select(Project).where(Project.id == uuid.UUID(pid_a)))).scalar_one()
    assert proj_a_row.webhook_secret_encrypted is not None
    assert proj_a_row.webhook_secret_encrypted.startswith("gAAAAA")
    assert secret_a not in proj_a_row.webhook_secret_encrypted

    # 3. Create Project B (owned by dev_user)
    c2 = await client.post(
        "/api/v1/projects/",
        json={
            "name": f"WH Proj B {uuid.uuid4().hex[:6]}",
            "repository_url": "https://github.com/org-b/repo-b.git",
            "default_branch": "main",
            "language_framework": "PYTHON_FASTAPI",
        },
        headers=dev_headers,
    )
    assert c2.status_code == 201
    pid_b = c2.json()["id"]
    secret_b = c2.json()["webhook_secret"]
    assert secret_b != secret_a

    # 4. Unknown project and invalid HMAC return identical 401
    payload_a = {
        "action": "push",
        "ref": "refs/heads/main",
        "repository": {"full_name": "org-a/repo-a", "clone_url": "https://github.com/org-a/repo-a.git"},
        "nonce": uuid.uuid4().hex,
    }
    raw_a = json.dumps(payload_a).encode("utf-8")

    r_unknown = await client.post(
        f"/api/v1/webhooks/github/{uuid.uuid4()}",
        content=raw_a,
        headers={"X-GitHub-Event": "push", "X-GitHub-Delivery": f"d-{uuid.uuid4().hex}", "X-Hub-Signature-256": _sign(raw_a, secret_a)},
    )
    r_bad_sig = await client.post(
        f"/api/v1/webhooks/github/{pid_a}",
        content=raw_a,
        headers={"X-GitHub-Event": "push", "X-GitHub-Delivery": f"d-{uuid.uuid4().hex}", "X-Hub-Signature-256": _sign(raw_a, secret_b)},
    )
    assert r_unknown.status_code == 401
    assert r_bad_sig.status_code == 401
    assert r_unknown.json() == r_bad_sig.json()

    # 5. Valid HMAC for Project A + mismatched repo (Project B's repo) is rejected
    payload_mismatch = {
        "action": "push",
        "repository": {"full_name": "org-b/repo-b", "clone_url": "https://github.com/org-b/repo-b.git"},
    }
    raw_mis = json.dumps(payload_mismatch).encode("utf-8")
    r_mis = await client.post(
        f"/api/v1/webhooks/github/{pid_a}",
        content=raw_mis,
        headers={"X-GitHub-Event": "push", "X-GitHub-Delivery": f"d-{uuid.uuid4().hex}", "X-Hub-Signature-256": _sign(raw_mis, secret_a)},
    )
    assert r_mis.status_code in (400, 403)

    # 6. Valid webhook A persists body_sha256 and DB-level replay blocks duplicate body across delivery IDs even with Redis down & LRU empty
    deliv_1 = f"d-{uuid.uuid4().hex}"
    r_ok = await client.post(
        f"/api/v1/webhooks/github/{pid_a}",
        content=raw_a,
        headers={"X-GitHub-Event": "push", "X-GitHub-Delivery": deliv_1, "X-Hub-Signature-256": _sign(raw_a, secret_a)},
    )
    assert r_ok.status_code == 202, r_ok.text
    ev = (await db_session.execute(select(WebhookEventModel).where(WebhookEventModel.delivery_id == deliv_1))).scalar_one()
    expected_sha = hashlib.sha256(raw_a).hexdigest()
    assert ev.body_sha256 == expected_sha

    from app.core import webhook_dedupe
    webhook_dedupe._WEBHOOK_BODY_LRU.clear()
    with patch("app.core.security.get_redis_client", return_value=None):
        r_dup = await client.post(
            f"/api/v1/webhooks/github/{pid_a}",
            content=raw_a,
            headers={"X-GitHub-Event": "push", "X-GitHub-Delivery": f"d-{uuid.uuid4().hex}", "X-Hub-Signature-256": _sign(raw_a, secret_a)},
        )
    assert r_dup.status_code == 202
    assert r_dup.json()["status"] == "DUPLICATE_IGNORED"

    # 7. Secret rotation (dev blocked from rotating Project A; admin succeeds and invalidates secret_a)
    r_rot_forbid = await client.post(f"/api/v1/projects/{pid_a}/webhook-secret/rotate", headers=dev_headers)
    assert r_rot_forbid.status_code in (403, 404)

    r_rot = await client.post(f"/api/v1/projects/{pid_a}/webhook-secret/rotate", headers=admin_headers)
    assert r_rot.status_code == 200, r_rot.text
    new_secret_a = r_rot.json()["webhook_secret"]
    assert new_secret_a != secret_a

    raw_a2 = json.dumps({**payload_a, "nonce": uuid.uuid4().hex}).encode("utf-8")
    r_old = await client.post(
        f"/api/v1/webhooks/github/{pid_a}",
        content=raw_a2,
        headers={"X-GitHub-Event": "push", "X-GitHub-Delivery": f"d-{uuid.uuid4().hex}", "X-Hub-Signature-256": _sign(raw_a2, secret_a)},
    )
    assert r_old.status_code == 401
    r_new = await client.post(
        f"/api/v1/webhooks/github/{pid_a}",
        content=raw_a2,
        headers={"X-GitHub-Event": "push", "X-GitHub-Delivery": f"d-{uuid.uuid4().hex}", "X-Hub-Signature-256": _sign(raw_a2, new_secret_a)},
    )
    assert r_new.status_code == 202

    # 8. Legacy global webhook disabled when ALLOW_GLOBAL_WEBHOOK_SECRET is False
    with patch.object(settings, "ALLOW_GLOBAL_WEBHOOK_SECRET", False):
        r_legacy = await client.post(
            "/api/v1/webhooks/github",
            content=raw_a2,
            headers={"X-GitHub-Event": "push", "X-GitHub-Delivery": f"d-{uuid.uuid4().hex}", "X-Hub-Signature-256": _sign(raw_a2, settings.GITHUB_WEBHOOK_SECRET)},
        )
        assert r_legacy.status_code == 401
        r_rep_legacy = await client.post(
            "/api/v1/repair/webhooks/github/pr-merged",
            content=raw_a2,
            headers={"X-GitHub-Event": "pull_request", "X-GitHub-Delivery": f"d-{uuid.uuid4().hex}", "X-Hub-Signature-256": _sign(raw_a2, settings.GITHUB_WEBHOOK_SECRET)},
        )
        assert r_rep_legacy.status_code == 401


@pytest.mark.asyncio
async def test_repair_webhook_per_project_secret_and_cross_tenant_block(
    client: AsyncClient,
    admin_headers: dict,
    dev_headers: dict,
    admin_user: User,
    db_session: AsyncSession,
):
    from datetime import datetime, timezone
    now = datetime.now(timezone.utc)

    c_a = await client.post(
        "/api/v1/projects/",
        json={
            "name": f"RepWH A {uuid.uuid4().hex[:6]}",
            "repository_url": "https://github.com/rep-a/app.git",
            "default_branch": "main",
            "language_framework": "PYTHON_FASTAPI",
        },
        headers=admin_headers,
    )
    c_b = await client.post(
        "/api/v1/projects/",
        json={
            "name": f"RepWH B {uuid.uuid4().hex[:6]}",
            "repository_url": "https://github.com/rep-b/app.git",
            "default_branch": "main",
            "language_framework": "PYTHON_FASTAPI",
        },
        headers=dev_headers,
    )
    assert c_a.status_code == 201 and c_b.status_code == 201
    pid_a, sec_a = uuid.UUID(c_a.json()["id"]), c_a.json()["webhook_secret"]
    pid_b, sec_b = uuid.UUID(c_b.json()["id"]), c_b.json()["webhook_secret"]

    # Seed PR belonging to Project B
    pr_num = 81000 + (uuid.uuid4().int % 9000)
    d_b = G2Defect(
        id=uuid.uuid4(), project_id=pid_b, defect_key=f"DEF-{uuid.uuid4().hex[:4]}",
        title="Bug B", description="Location: app/x.py", severity="MAJOR",
        status="PR_OPEN", source="AUTOMATED_TEST", created_at=now,
    )
    j_b = G2RepairJob(
        id=uuid.uuid4(), defect_id=d_b.id, project_id=pid_b, source_commit_sha="a" * 40,
        base_branch="main", status="COMPLETED", engine_version="2.0.0",
        config_hash="b" * 64, request_hash="c" * 64, created_at=now,
    )
    cand_b = G2RepairCandidate(
        id=uuid.uuid4(), repair_job_id=j_b.id, defect_id=d_b.id, candidate_rank=1,
        generation_method="DETERMINISTIC", mutator_type="M", base_commit_sha="a" * 40,
        target_file="app/x.py", target_ast_hash="d" * 64, target_node_type="Return",
        patch_diff="+pass", patch_sha256="e" * 64, candidate_hash="f" * 64,
        status="VERIFIED", created_at=now,
    )
    pr_b = G2RepairPullRequest(
        id=uuid.uuid4(), defect_id=d_b.id, repair_job_id=j_b.id, repair_candidate_id=cand_b.id,
        github_pr_number=pr_num, github_pr_url=f"https://github.com/rep-b/app/pull/{pr_num}",
        branch_name="fix/b", base_branch="main", commit_sha="a" * 40,
        pr_status="OPEN", post_merge_verified=False,
        created_at=now,
    )
    db_session.add_all([d_b, j_b, cand_b, pr_b])
    await db_session.commit()

    payload_b = {
        "action": "closed",
        "pull_request": {"number": pr_num, "merged": True},
        "repository": {"full_name": "rep-b/app", "clone_url": "https://github.com/rep-b/app.git"},
    }
    raw_b = json.dumps(payload_b).encode("utf-8")

    # Project A's webhook cannot close Project B's PR (mismatch rejected before PR lookup closes anything)
    payload_spoof = {
        "action": "closed",
        "pull_request": {"number": pr_num, "merged": True},
        "repository": {"full_name": "rep-a/app", "clone_url": "https://github.com/rep-a/app.git"},
    }
    raw_spoof = json.dumps(payload_spoof).encode("utf-8")
    r_cross = await client.post(
        f"/api/v1/repair/webhooks/github/{pid_a}/pr-merged",
        content=raw_spoof,
        headers={"X-GitHub-Event": "pull_request", "X-GitHub-Delivery": f"d-{uuid.uuid4().hex}", "X-Hub-Signature-256": _sign(raw_spoof, sec_a)},
    )
    assert r_cross.status_code == 200
    assert r_cross.json()["status"] == "ignored"
    await db_session.refresh(d_b)
    assert d_b.status == "PR_OPEN"

    # Unknown project & invalid signature return identical 401
    r_unk = await client.post(
        f"/api/v1/repair/webhooks/github/{uuid.uuid4()}/pr-merged",
        content=raw_b,
        headers={"X-GitHub-Event": "pull_request", "X-GitHub-Delivery": f"d-{uuid.uuid4().hex}", "X-Hub-Signature-256": _sign(raw_b, sec_b)},
    )
    r_bad = await client.post(
        f"/api/v1/repair/webhooks/github/{pid_b}/pr-merged",
        content=raw_b,
        headers={"X-GitHub-Event": "pull_request", "X-GitHub-Delivery": f"d-{uuid.uuid4().hex}", "X-Hub-Signature-256": _sign(raw_b, sec_a)},
    )
    assert r_unk.status_code == 401 and r_bad.status_code == 401
    assert r_unk.json() == r_bad.json()

    # Valid Project B signature + matching repo closes Project B defect
    r_ok = await client.post(
        f"/api/v1/repair/webhooks/github/{pid_b}/pr-merged",
        content=raw_b,
        headers={"X-GitHub-Event": "pull_request", "X-GitHub-Delivery": f"d-{uuid.uuid4().hex}", "X-Hub-Signature-256": _sign(raw_b, sec_b)},
    )
    assert r_ok.status_code == 200
    await db_session.refresh(d_b)
    assert d_b.status == "CLOSED"
