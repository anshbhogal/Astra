"""WS8(5) failing-first & permanent tests: reaper deletes stale /app/workspaces/{analysis_id} without RUNNING row."""

import os
import uuid
from datetime import datetime, timedelta, timezone

import pytest

from app.models.domain import AnalysisStage, AnalysisStatus, LanguageFramework, Project, ProjectAnalysis, User, UserRole
from app.core.security import get_password_hash
from app.tasks.reaper import (
    DEFAULT_STUCK_JOB_AGE_SECONDS,
    STUCK_JOB_GRACE_SECONDS,
    TASK_TIME_LIMIT_SECONDS,
    reap_stuck_jobs_async,
)


@pytest.mark.asyncio
async def test_reaper_deletes_stale_orphan_and_finished_workspaces_preserving_running_and_fresh(
    db_session, tmp_path, monkeypatch
):
    uid = uuid.uuid4()
    u = User(
        id=uid,
        email=f"ws8reap_{uid.hex[:8]}@example.com",
        hashed_password=get_password_hash("StrongPassword!123"),
        full_name="WS8 Reaper",
        role=UserRole.ADMIN,
        is_active=True,
        is_approved=True,
    )
    proj = Project(
        id=uuid.uuid4(),
        name="WS8 Reaper Proj",
        repository_url="https://github.com/acme/ws8-reap.git",
        default_branch="main",
        language_framework=LanguageFramework.PYTHON_FASTAPI,
        owner_id=uid,
    )
    db_session.add_all([u, proj])
    await db_session.flush()

    now = datetime.now(timezone.utc)
    fresh_started = now - timedelta(seconds=120)
    stale_started = now - timedelta(seconds=DEFAULT_STUCK_JOB_AGE_SECONDS + 300)

    running_analysis = ProjectAnalysis(
        id=uuid.uuid4(),
        project_id=proj.id,
        repository_url=proj.repository_url,
        branch="main",
        status=AnalysisStatus.RUNNING,
        current_stage=AnalysisStage.CLONING,
        started_at=fresh_started,
    )
    completed_analysis = ProjectAnalysis(
        id=uuid.uuid4(),
        project_id=proj.id,
        repository_url=proj.repository_url,
        branch="main",
        status=AnalysisStatus.COMPLETED,
        current_stage=AnalysisStage.FINISHED,
        started_at=stale_started,
    )
    db_session.add_all([running_analysis, completed_analysis])
    await db_session.commit()

    ws_root = tmp_path / "workspaces"
    ws_root.mkdir()
    outside_dir = tmp_path / "outside_secret"
    outside_dir.mkdir()
    outside_marker = outside_dir / "keep.txt"
    outside_marker.write_text("must survive", encoding="utf-8")

    # 1. Orphan dir (no DB row) older than 960s, with read-only git pack file
    orphan_stale_id = uuid.uuid4()
    orphan_stale = ws_root / str(orphan_stale_id)
    (orphan_stale / "repository" / ".git" / "objects").mkdir(parents=True)
    ro_file = orphan_stale / "repository" / ".git" / "objects" / "pack.idx"
    ro_file.write_text("idx", encoding="utf-8")
    os.chmod(ro_file, 0o444)

    # 2. Completed analysis dir older than 960s
    completed_dir = ws_root / str(completed_analysis.id)
    (completed_dir / "repository").mkdir(parents=True)
    (completed_dir / "repository" / "app.py").write_text("x=1\n", encoding="utf-8")

    # 3. Orphan dir NEWER than 960s (fresh)
    orphan_fresh = ws_root / str(uuid.uuid4())
    orphan_fresh.mkdir()

    # 4. Active RUNNING analysis dir (even if dir mtime is old, DB row is RUNNING!)
    running_dir = ws_root / str(running_analysis.id)
    (running_dir / "repository").mkdir(parents=True)

    # 5. Symlink pretending to be an old UUID workspace dir
    symlink_dir = ws_root / str(uuid.uuid4())
    try:
        symlink_dir.symlink_to(outside_dir, target_is_directory=True)
    except OSError:
        symlink_dir = None

    old_epoch = (now - timedelta(seconds=DEFAULT_STUCK_JOB_AGE_SECONDS + 120)).timestamp()
    for p in (orphan_stale, completed_dir, running_dir):
        os.utime(p, (old_epoch, old_epoch))

    monkeypatch.setenv("ASTRA_WORKSPACES_DIR", str(ws_root))
    assert TASK_TIME_LIMIT_SECONDS + STUCK_JOB_GRACE_SECONDS == DEFAULT_STUCK_JOB_AGE_SECONDS == 960

    await reap_stuck_jobs_async(db=db_session)

    assert not orphan_stale.exists(), f"Stale orphan dir still exists: {orphan_stale}"
    assert not completed_dir.exists(), f"Stale completed dir still exists: {completed_dir}"
    assert orphan_fresh.exists(), "Fresh orphan dir should NOT be deleted before grace period"
    assert running_dir.exists(), "Workspace with active RUNNING ProjectAnalysis row must be preserved"
    assert outside_marker.exists(), "Symlink target outside workspaces was harmed!"
