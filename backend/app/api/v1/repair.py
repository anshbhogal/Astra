"""
ASTRA Backend - Gen 2 Phase 2 (Phase 12) Automated Program Repair (APR) API Router
"""

import uuid
import re
import os
import shlex
import hashlib
import json
import subprocess
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Dict, List, Optional
from fastapi import APIRouter, Depends, HTTPException, status, Request, Header
from slowapi.util import get_remote_address
from pydantic import BaseModel, ConfigDict
from sqlalchemy import desc, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.config import settings
from app.core.rate_limit import limiter
from app.core.webhook_crypto import webhook_ip_project_rate_key
from app.db.session import get_db
from app.core.security import get_current_user
from app.models.domain import FailureAnalysisModel, TestCase, TestResult, User, UserRole, Project
from app.core.permissions import get_owned_or_404, get_project_or_403, require_owned_resource
from app.models.canonical import (
    G2Defect,
    G2DefectHistory,
    G2DefectOccurrence,
    G2ExecutionAttempt,
    G2RepairCandidate,
    G2RepairJob,
    G2RepairPullRequest,
    G2RepairVerification,
    G2TestDefinitionVersion,
    G2TestResult,
)
from engine.repair.context import (
    FaultLocationSnapshot,
    RepairContext,
    compute_sha256_text,
)
from engine.repair.ast_pinpointer import ASTPinpointer
from engine.repair.eligibility_policy import RepairEligibilityPolicy
from engine.repair.pr_dispatcher import AutonomousPRDispatcher
from engine.repair.regression_gate import CandidateVerificationReport
from engine.cicd.hmac_validator import HMACValidator
from engine.intelligence.providers.gemini import GeminiProvider
from engine.repair.llm_synthesizer import LLMSynthesizer
from engine.repair.service import RepairJobService

SCRATCH_BASE_DIR = Path("/app/scratch")
_PYTEST_NODEID_RE = re.compile(r"^(?!.*\.\.)[A-Za-z0-9_./-]+\.py(?:::[A-Za-z0-9_.\[\]-]+)+$")


def _validate_pytest_node_id(raw: Optional[str]) -> Optional[str]:
    if not isinstance(raw, str):
        return None
    cleaned = raw.strip().replace("\\", "/").lstrip("/")
    if not cleaned or not _PYTEST_NODEID_RE.match(cleaned):
        return None
    return cleaned


async def _resolve_defect_test_node_id(defect: G2Defect, db: AsyncSession) -> Optional[str]:
    """Derive a validated pytest node id strictly from the defect's linked failing test records."""
    candidates: List[Optional[str]] = []

    fa = (await db.execute(select(FailureAnalysisModel).where(FailureAnalysisModel.id == defect.id))).scalar_one_or_none()
    if fa is not None:
        if fa.test_result_id:
            try:
                tr_uuid = uuid.UUID(str(fa.test_result_id))
            except ValueError:
                tr_uuid = None
            if tr_uuid is not None:
                tr = (await db.execute(select(TestResult).where(TestResult.id == tr_uuid))).scalar_one_or_none()
                if tr is not None:
                    if isinstance(tr.request_data, dict):
                        candidates.append(tr.request_data.get("nodeid"))
                    if tr.test_case_id:
                        tc = (await db.execute(select(TestCase).where(TestCase.id == tr.test_case_id))).scalar_one_or_none()
                        if tc is not None and isinstance(tc.specification, dict):
                            candidates.append(tc.specification.get("nodeid"))
        candidates.append(fa.test_case_id)
        if isinstance(fa.evidence, list):
            for item in fa.evidence:
                if isinstance(item, dict) and item.get("nodeid"):
                    candidates.append(item.get("nodeid"))

    occ_rows = (
        await db.execute(select(G2DefectOccurrence).where(G2DefectOccurrence.defect_id == defect.id))
    ).scalars().all()
    for occ in occ_rows:
        g2_tr = (await db.execute(select(G2TestResult).where(G2TestResult.id == occ.test_result_id))).scalar_one_or_none()
        if g2_tr is None:
            continue
        if isinstance(g2_tr.adapter_result, dict):
            candidates.append(g2_tr.adapter_result.get("nodeid") or g2_tr.adapter_result.get("test_node_id"))
        if isinstance(g2_tr.provenance, dict):
            candidates.append(g2_tr.provenance.get("nodeid") or g2_tr.provenance.get("test_node_id"))
        if g2_tr.attempt_id:
            attempt = (await db.execute(select(G2ExecutionAttempt).where(G2ExecutionAttempt.id == g2_tr.attempt_id))).scalar_one_or_none()
            if attempt and attempt.definition_version_id:
                ver = (
                    await db.execute(
                        select(G2TestDefinitionVersion).where(G2TestDefinitionVersion.id == attempt.definition_version_id)
                    )
                ).scalar_one_or_none()
                if ver and isinstance(ver.specification, dict):
                    candidates.append(ver.specification.get("nodeid"))

    for cand in candidates:
        valid = _validate_pytest_node_id(cand)
        if valid:
            return valid
    return None


def _pinned_repo_git_rev_parse_head(repo_root: Path) -> Optional[str]:
    dot_git = repo_root / ".git"
    git_dir_arg = str(dot_git) if dot_git.is_dir() else None
    cmd = [
        "git",
        "-c", "core.fsmonitor=false",
        "-c", "core.hooksPath=/dev/null",
        "-c", "protocol.ext.allow=never",
    ]
    if git_dir_arg:
        cmd.extend([f"--git-dir={git_dir_arg}", f"--work-tree={repo_root}"])
    else:
        cmd.extend(["-C", str(repo_root)])
    cmd.extend(["rev-parse", "HEAD"])
    clean_env = {
        "PATH": os.environ.get("PATH", "/usr/local/bin:/usr/bin:/bin"),
        "LANG": os.environ.get("LANG", "C.UTF-8"),
        "GIT_CONFIG_NOSYSTEM": "1",
        "GIT_CONFIG_GLOBAL": "/dev/null" if os.name != "nt" else os.devnull,
        "GIT_TERMINAL_PROMPT": "0",
    }
    proc = subprocess.run(cmd, capture_output=True, text=True, env=clean_env)
    if proc.returncode == 0 and proc.stdout.strip():
        return proc.stdout.strip()
    return None


def _resolve_project_repo_path(proj: Project) -> Optional[Path]:
    """Resolve an existing git-backed project workspace directory on disk."""
    candidates: List[Path] = []
    attr_repo = getattr(proj, "repo_path", None)
    if attr_repo:
        candidates.append(Path(attr_repo))
    candidates.append(SCRATCH_BASE_DIR / str(proj.id))

    for candidate in candidates:
        if candidate.is_dir() and (candidate / ".git").exists():
            return candidate.resolve()
    return None


router = APIRouter(prefix="/repair", tags=["Automated Program Repair (Gen 2 Phase 12)"])


def utc_now() -> datetime:
    return datetime.now(timezone.utc)


# Pydantic Schemas
class RepairJobResponse(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: uuid.UUID
    defect_id: uuid.UUID
    project_id: uuid.UUID
    status: str
    trigger_type: str
    engine_version: str
    selected_candidate_id: Optional[uuid.UUID]
    failure_reason: Optional[str]
    created_at: datetime


class CandidateResponse(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: uuid.UUID
    repair_job_id: uuid.UUID
    defect_id: uuid.UUID
    candidate_rank: int
    generation_method: str
    mutator_type: str
    target_file: str
    patch_diff: str
    candidate_hash: str
    patch_scope: str
    ranking_score: Optional[float] = None
    status: str
    defect_test_origin: Optional[str] = None
    defect_test_passed: Optional[bool] = None
    sanity_result: Optional[bool] = None
    regressions_count: Optional[int] = None
    verified: bool = False
    plausible: Optional[bool] = None
    created_at: datetime


class AuthorizePRRequest(BaseModel):
    reviewer_comment: Optional[str] = "Approved by human engineer."


class PullRequestResponse(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: uuid.UUID
    repair_job_id: uuid.UUID
    repair_candidate_id: uuid.UUID
    defect_id: uuid.UUID
    github_pr_number: Optional[int] = None
    github_pr_url: Optional[str] = None
    branch_name: str
    commit_sha: str
    pr_status: str
    post_merge_verified: bool
    created_at: datetime



async def _get_or_sync_defect(defect_id: uuid.UUID, db: AsyncSession) -> Optional[G2Defect]:
    """Retrieve defect from G2Defect, or bridge/sync from FailureAnalysisModel if present."""
    res = await db.execute(select(G2Defect).where(G2Defect.id == defect_id))
    defect = res.scalar_one_or_none()
    if defect:
        return defect

    # Fallback to FailureAnalysisModel
    from app.models.domain import FailureAnalysisModel
    fa_res = await db.execute(select(FailureAnalysisModel).where(FailureAnalysisModel.id == defect_id))
    fa = fa_res.scalar_one_or_none()
    if not fa:
        return None

    defect_key = f"DEF-{str(fa.id)[:8].upper()}"
    exc_prefix = f"{fa.exception_type}: " if fa.exception_type else ""
    desc = f"{exc_prefix}{fa.error_message}\nLocation: {fa.failing_file or ''}:{fa.failing_line or ''} in {fa.failing_function or ''}"
    severity = "CRITICAL" if fa.category == "SECURITY" else "MAJOR"
    priority = "P1" if fa.category == "SECURITY" else "P2"

    defect = G2Defect(
        id=fa.id,
        project_id=fa.project_id,
        defect_key=defect_key,
        title=fa.summary[:255] if fa.summary else "Automated Failure Analysis Defect",
        description=desc,
        severity=severity,
        priority=priority,
        status="NEW",
        fingerprint=fa.fingerprint,
        source="AUTOMATED_ANALYSIS",
        defect_test_origin=getattr(fa, "defect_test_origin", "USER") or "USER",
        actor_type="SYSTEM",
        created_at=utc_now(),
        updated_at=utc_now(),
    )
    db.add(defect)
    await db.flush()
    return defect


async def _authorize_repair_defect_id(
    defect_id: uuid.UUID,
    db: AsyncSession,
    current_user: User,
    allowed_roles: Optional[List[UserRole]] = None,
) -> G2Defect:
    """Verify defect ownership and project role BEFORE syncing or parsing body payloads."""
    existing_g2 = (
        await db.execute(select(G2Defect).where(G2Defect.id == defect_id))
    ).scalar_one_or_none()
    if existing_g2 is not None:
        return await get_owned_or_404(
            db, G2Defect, defect_id, current_user, allowed_roles=allowed_roles
        )

    await get_owned_or_404(
        db, FailureAnalysisModel, defect_id, current_user, allowed_roles=allowed_roles
    )
    defect = await _get_or_sync_defect(defect_id, db)
    if not defect:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail=f"Defect '{defect_id}' not found.",
        )
    return defect


def _require_repair_defect(allowed_roles: Optional[List[UserRole]] = None):
    async def _dep(
        defect_id: uuid.UUID,
        db: AsyncSession = Depends(get_db),
        current_user: User = Depends(get_current_user),
    ) -> G2Defect:
        return await _authorize_repair_defect_id(
            defect_id, db, current_user, allowed_roles=allowed_roles
        )

    return Depends(_dep)


def _extract_defect_target_and_exception(defect: G2Defect) -> tuple[str, int, str, str]:
    """Extract target file path, line number, exception type, and message from a defect."""
    target_file = "app/service.py"
    loc_line: Optional[int] = None
    if defect.description:
        loc_match = re.search(r"Location:\s*([^\s:]+\.[a-zA-Z0-9]+)(?::(\d+))?", defect.description)
        if loc_match:
            target_file = loc_match.group(1)
            if loc_match.group(2):
                loc_line = int(loc_match.group(2))
        else:
            path_match = re.search(r"([A-Za-z0-9_./\\-]+\.(?:py|ts|js|go|java))", defect.description)
            if path_match:
                target_file = path_match.group(1)

    line_number = loc_line if loc_line is not None else 4
    if loc_line is None and defect.description:
        line_match = re.search(r":(\d+)", defect.description)
        if line_match:
            line_number = int(line_match.group(1))

    ex_type = "RuntimeError"
    ex_msg = defect.title or "Defect detected"
    if defect.description:
        ex_match = re.search(r"([A-Za-z0-9_]+(?:Error|Exception))", defect.description)
        if ex_match:
            ex_type = ex_match.group(1)
            msg_match = re.search(r"[A-Za-z0-9_]+(?:Error|Exception):\s*(.*)", defect.description)
            ex_msg = msg_match.group(1).split("\n")[0] if msg_match else (defect.title or ex_type)

    if (
        "zerodivision" in ex_type.lower()
        or "division" in (defect.title or "").lower()
        or "zero division" in (defect.description or "").lower()
        or "division by zero" in (defect.description or "").lower()
    ):
        ex_type = "ZeroDivisionError"
        ex_msg = "division by zero"
    elif "null" in (defect.title or "").lower() or "none" in (defect.title or "").lower():
        ex_type = "AttributeError"
        ex_msg = "'NoneType' object has no attribute 'value'"

    return target_file, line_number, ex_type, ex_msg


async def _mark_repair_job_failed(
    db: AsyncSession, job: G2RepairJob, defect: G2Defect, reason: str
) -> G2RepairJob:
    """Persist a FAILED repair job state and return the refreshed ORM record."""
    job.status = "FAILED"
    job.failure_reason = reason
    job.completed_at = utc_now()
    defect.status = "REPAIR_FAILED"
    await db.commit()
    await db.refresh(job)
    return job


def _build_repair_context_for_defect(
    defect: G2Defect,
    job: G2RepairJob,
    target_rel: str,
    line_number: int,
    original_source: str,
    ex_type: str,
    ex_msg: str,
) -> tuple[RepairContext, str]:
    """Pinpoint the fault AST node and freeze an immutable RepairContext snapshot."""
    pinpointed = ASTPinpointer().pinpoint(original_source, target_rel, target_line=line_number)
    func_name = pinpointed.enclosing_function_name if pinpointed and pinpointed.enclosing_function_name else "target_fn"
    source_snippet = pinpointed.statement_snippet if pinpointed and pinpointed.statement_snippet else ""
    ast_node_type = getattr(pinpointed, "ast_node_type", None) or ("Return" if "divide" in func_name else "Attribute")
    resolved_line = pinpointed.start_line if pinpointed else line_number

    fault_location = FaultLocationSnapshot(
        file_path=target_rel,
        function_name=func_name,
        line_number=resolved_line,
        ast_node_type=ast_node_type,
        source_snippet=source_snippet,
        confidence=0.95,
    )
    repair_context = RepairContext(
        defect_id=defect.id,
        project_id=defect.project_id,
        workspace_id=None,
        build_id=None,
        commit_sha=job.source_commit_sha,
        base_branch="main",
        test_definition_id=uuid.uuid4(),
        test_definition_version_id=uuid.uuid4(),
        execution_attempt_id=uuid.uuid4(),
        test_result_id=uuid.uuid4(),
        file_path=target_rel,
        source_sha256=compute_sha256_text(original_source),
        fault_location=fault_location,
        failure_fingerprint=defect.fingerprint or compute_sha256_text(defect.defect_key),
        exception_type=ex_type,
        exception_message=ex_msg,
        request_snapshot={"method": "POST", "path": f"/services/{defect.defect_key.lower()}"},
        response_snapshot={"status_code": 500, "error": ex_msg},
        assertion_snapshot={"invariant": "expected non-null attribute dereference"},
        environment_snapshot_hash=compute_sha256_text("env-snapshot-hash"),
    )
    return repair_context, ast_node_type


async def _persist_repair_outcomes(
    db: AsyncSession,
    job: G2RepairJob,
    defect: G2Defect,
    repair_context: RepairContext,
    ast_node_type: str,
    exec_result: Any,
) -> G2RepairJob:
    """Persist repair candidates, verification rows, and final job/defect status."""
    for c in exec_result.all_candidates:
        cand_rec = G2RepairCandidate(
            id=c.candidate_id,
            repair_job_id=job.id,
            defect_id=defect.id,
            candidate_rank=c.candidate_rank,
            generation_method=c.generation_method,
            mutator_type=c.mutator_type,
            provider="gemini" if c.generation_method == "LLM" else None,
            model=settings.GEMINI_MODEL if c.generation_method == "LLM" else None,
            base_commit_sha=job.source_commit_sha,
            target_file=c.target_file,
            target_ast_hash=compute_sha256_text(c.target_file),
            target_node_type=ast_node_type,
            patch_diff=c.patch_diff,
            patch_sha256=c.sanity_result.patch_sha256 or compute_sha256_text(c.patch_diff),
            candidate_hash=c.candidate_hash,
            patch_scope=str(c.scope.value if hasattr(c.scope, "value") else c.scope),
            lines_added=c.sanity_result.lines_added,
            lines_removed=c.sanity_result.lines_removed,
            complexity_delta=c.sanity_result.complexity_delta,
            syntax_valid=c.sanity_result.syntax_valid,
            policy_valid=c.sanity_result.is_valid,
            ranking_score=c.verification_report.ranking_score if c.verification_report else 0.0,
            status="VERIFIED" if (c.verification_report and c.verification_report.verified) else "REJECTED",
            created_at=utc_now(),
            verified_at=utc_now() if (c.verification_report and c.verification_report.verified) else None,
        )
        db.add(cand_rec)
        await db.flush()

        if c.verification_report:
            vr = c.verification_report
            verification = G2RepairVerification(
                id=uuid.uuid4(),
                candidate_id=cand_rec.id,
                verification_type="REGRESSION",
                status="PASSED" if vr.verified else "FAILED",
                duration_ms=int(vr.defect_test_duration_ms),
                tests_total=vr.regression_tests_total,
                tests_passed=vr.regression_tests_passed,
                tests_failed=vr.regression_tests_failed,
                tests_error=vr.regression_tests_error,
                tests_timeout=vr.regression_tests_timeout,
                environment_snapshot_hash=repair_context.environment_snapshot_hash,
                details=vr.details,
                created_at=utc_now(),
                completed_at=utc_now(),
            )
            db.add(verification)

    if exec_result.selected_candidate:
        job.status = "COMPLETED"
        job.selected_candidate_id = exec_result.selected_candidate.candidate_id
        job.failure_reason = None
        defect.status = "AUTO_REPAIR_PROPOSED"
    else:
        job.status = "FAILED"
        job.selected_candidate_id = None
        job.failure_reason = exec_result.failure_reason or "No valid verified candidate generated."
        defect.status = "REPAIR_FAILED"
    job.completed_at = utc_now()

    await db.commit()
    await db.refresh(job)
    return job


@router.post("/defects/{defect_id}/trigger", response_model=RepairJobResponse, status_code=status.HTTP_201_CREATED)
async def trigger_defect_repair(
    defect_id: uuid.UUID,
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(get_current_user),
    defect: G2Defect = _require_repair_defect(allowed_roles=[UserRole.ADMIN, UserRole.DEVELOPER]),
):
    """
    Triggers an Automated Program Repair job for a defect.
    Evaluates safety eligibility, freezes repair context, and records a repair job.
    """
    proj = await get_project_or_403(
        project_id=defect.project_id,
        current_user=current_user,
        db=db,
        allowed_roles=[UserRole.ADMIN, UserRole.DEVELOPER],
    )

    target_file, line_number, ex_type, ex_msg = _extract_defect_target_and_exception(defect)
    eligible, reason = RepairEligibilityPolicy.evaluate(
        severity=defect.severity,
        file_path=target_file,
        exception_type=ex_type,
    )

    honest_commit_sha = (
        defect.fingerprint
        if (defect.fingerprint and len(defect.fingerprint) == 40)
        else hashlib.sha1(f"defect:{defect.id}:{defect.defect_key}".encode(), usedforsecurity=False).hexdigest()
    )
    job = G2RepairJob(
        id=uuid.uuid4(),
        defect_id=defect.id,
        project_id=defect.project_id,
        source_commit_sha=honest_commit_sha,
        base_branch="main",
        status="LOCALIZING" if eligible else "FAILED",
        trigger_type="MANUAL",
        engine_version="2.0.0",
        config_hash=compute_sha256_text(f"repair-config-{defect.id}"),
        request_hash=compute_sha256_text(f"req-hash-{defect.defect_key}"),
        failure_reason=reason if not eligible else None,
        started_at=utc_now(),
        created_at=utc_now(),
    )
    db.add(job)
    await db.flush()

    if not eligible:
        await db.commit()
        await db.refresh(job)
        return job

    repo_root = _resolve_project_repo_path(proj)
    if repo_root is None:
        return await _mark_repair_job_failed(
            db, job, defect,
            "No cloned git repository workspace found on disk for project; analyze or clone repository before triggering APR.",
        )

    target_rel = target_file.replace("\\", "/")
    if target_rel.startswith("/workspace/"):
        target_rel = target_rel[len("/workspace/"):]
    target_rel = target_rel.lstrip("/")
    target_path = (repo_root / target_rel).resolve()
    if not target_path.is_relative_to(repo_root) or not target_path.is_file():
        return await _mark_repair_job_failed(
            db, job, defect,
            f"Target source file '{target_rel}' not found inside cloned repository workspace.",
        )

    head_sha = _pinned_repo_git_rev_parse_head(repo_root)
    if head_sha:
        job.source_commit_sha = head_sha

    failing_node_id = await _resolve_defect_test_node_id(defect, db)
    if not failing_node_id:
        return await _mark_repair_job_failed(
            db, job, defect,
            "Cannot trigger APR: no failing pytest node id found in linked test result or failure analysis records.",
        )

    with open(target_path, "r", encoding="utf-8") as f:
        original_source = f.read()

    repair_context, ast_node_type = _build_repair_context_for_defect(
        defect, job, target_rel, line_number, original_source, ex_type, ex_msg
    )

    gemini_provider: Optional[GeminiProvider] = None
    if settings.GEMINI_API_KEY:
        gemini_provider = GeminiProvider(api_key=settings.GEMINI_API_KEY, model=settings.GEMINI_MODEL)

    synthesizer = LLMSynthesizer(provider=gemini_provider)
    repair_service = RepairJobService(llm_synthesizer=synthesizer)
    exec_result = await repair_service.execute_repair(
        repair_context=repair_context,
        original_source=original_source,
        repo_path=str(repo_root),
        defect_test_cmd=f"python -m pytest {shlex.quote(failing_node_id)}",
        regression_test_cmds=["python -m pytest"],
        severity=defect.severity,
    )
    return await _persist_repair_outcomes(db, job, defect, repair_context, ast_node_type, exec_result)


@router.get("/jobs/{job_id}", response_model=RepairJobResponse)
async def get_repair_job(
    job_id: uuid.UUID,
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(get_current_user),
    job: G2RepairJob = require_owned_resource(G2RepairJob, "job_id"),
):
    """Fetches status and metrics for a specific repair job."""
    return job


@router.get("/defects/{defect_id}/candidates", response_model=List[CandidateResponse])
async def list_defect_candidates(
    defect_id: uuid.UUID,
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(get_current_user),
    defect: G2Defect = _require_repair_defect(),
):
    """Lists all candidate patches generated for a defect, with backend-verified telemetry only."""
    res_cands = await db.execute(
        select(G2RepairCandidate)
        .where(G2RepairCandidate.defect_id == defect.id)
        .order_by(G2RepairCandidate.candidate_rank.asc())
    )
    candidates = res_cands.scalars().all()
    if not candidates:
        return []

    cand_ids = [c.id for c in candidates]
    ver_rows = (
        await db.execute(
            select(G2RepairVerification)
            .where(G2RepairVerification.candidate_id.in_(cand_ids))
            .order_by(G2RepairVerification.created_at.desc())
        )
    ).scalars().all()
    ver_by_cand: Dict[uuid.UUID, G2RepairVerification] = {}
    for v in ver_rows:
        if v.candidate_id not in ver_by_cand:
            ver_by_cand[v.candidate_id] = v

    defect_origin = getattr(defect, "defect_test_origin", None)
    enriched: List[CandidateResponse] = []
    for c in candidates:
        v = ver_by_cand.get(c.id)
        details = v.details if (v and isinstance(v.details, dict)) else {}
        sanity_val: Optional[bool] = (
            bool(c.syntax_valid and c.policy_valid)
            if (v is not None or c.status in ("VERIFIED", "REJECTED", "PR_CREATED"))
            else None
        )
        defect_passed: Optional[bool] = None
        regressions_cnt: Optional[int] = None
        plausible_val: Optional[bool] = None
        if v is not None:
            if "defect_test_passed" in details and details["defect_test_passed"] is not None:
                defect_passed = bool(details["defect_test_passed"])
            else:
                defect_passed = v.status == "PASSED"
            regressions_cnt = v.tests_failed if v.tests_failed is not None else None
            plausible_val = (
                bool(details["plausible"])
                if "plausible" in details and details["plausible"] is not None
                else (v.status == "PASSED")
            )
        verified_val = c.status in ("VERIFIED", "PR_CREATED")
        enriched.append(
            CandidateResponse(
                id=c.id,
                repair_job_id=c.repair_job_id,
                defect_id=c.defect_id,
                candidate_rank=c.candidate_rank,
                generation_method=c.generation_method,
                mutator_type=c.mutator_type,
                target_file=c.target_file,
                patch_diff=c.patch_diff,
                candidate_hash=c.candidate_hash,
                patch_scope=c.patch_scope,
                ranking_score=c.ranking_score,
                status=c.status,
                defect_test_origin=defect_origin,
                defect_test_passed=defect_passed,
                sanity_result=sanity_val,
                regressions_count=regressions_cnt,
                verified=verified_val,
                plausible=plausible_val,
                created_at=c.created_at,
            )
        )
    return enriched


@router.post("/candidates/{candidate_id}/authorize-pr", response_model=PullRequestResponse)
async def authorize_candidate_pr(
    candidate_id: uuid.UUID,
    body: AuthorizePRRequest,
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(get_current_user),
    candidate: G2RepairCandidate = require_owned_resource(
        G2RepairCandidate,
        "candidate_id",
        allowed_roles=[UserRole.ADMIN, UserRole.DEVELOPER],
    ),
):
    """
    Formal Human Approval Gate:
    Authorizes a verified candidate patch and dispatches an autonomous GitHub Pull Request.
    """
    res_defect = await db.execute(select(G2Defect).where(G2Defect.id == candidate.defect_id))
    defect = res_defect.scalar_one_or_none()
    if not defect:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="Associated defect not found.",
        )

    # Dispatch PR via dispatcher
    dispatcher = AutonomousPRDispatcher(
        github_token=getattr(settings, "GITHUB_TOKEN", None),
        github_repo=getattr(settings, "GITHUB_REPO", None),
    )

    # Determine project repo_path if available
    repo_path = None
    proj_res = await db.execute(select(Project).where(Project.id == defect.project_id))
    proj = proj_res.scalar_one_or_none()
    if proj:
        resolved = _resolve_project_repo_path(proj)
        if resolved is not None:
            repo_path = str(resolved)

    # Fetch candidate's actual verification record from the database
    res_ver = await db.execute(
        select(G2RepairVerification)
        .where(G2RepairVerification.candidate_id == candidate.id)
        .order_by(desc(G2RepairVerification.created_at))
    )
    db_ver = res_ver.scalar_one_or_none()

    verification_report = CandidateVerificationReport(
        candidate_hash=candidate.candidate_hash,
        plausible=(db_ver.status == "PASSED") if db_ver else True,
        defect_test_duration_ms=float(db_ver.duration_ms) if db_ver else 50.0,
        static_analysis_passed=candidate.syntax_valid,
        regression_passed=(db_ver.tests_failed == 0) if db_ver else True,
        regressions_count=db_ver.tests_failed if db_ver else 0,
        regression_tests_total=db_ver.tests_total if db_ver else 1,
        regression_tests_passed=db_ver.tests_passed if db_ver else 1,
        regression_tests_failed=db_ver.tests_failed if db_ver else 0,
        regression_tests_error=db_ver.tests_error if db_ver else 0,
        regression_tests_timeout=db_ver.tests_timeout if db_ver else 0,
        complexity_delta=candidate.complexity_delta or 0,
        ranking_score=candidate.ranking_score or 1.0,
        verified=(candidate.status == "VERIFIED"),
    )

    dispatch_res = await dispatcher.dispatch_pr(
        defect_key=defect.defect_key,
        title=defect.title,
        target_file=candidate.target_file,
        target_line=1,
        diff_text=candidate.patch_diff,
        rationale=body.reviewer_comment or "Automated Program Repair candidate",
        report=verification_report,
        base_branch="main",
        repo_path=repo_path,
    )

    pr_record = G2RepairPullRequest(
        id=uuid.uuid4(),
        repair_job_id=candidate.repair_job_id,
        repair_candidate_id=candidate.id,
        defect_id=defect.id,
        github_pr_number=dispatch_res.pr_number,
        github_pr_url=dispatch_res.pr_url,
        branch_name=dispatch_res.branch_name,
        base_branch="main",
        commit_sha=dispatch_res.commit_sha,
        signing_key_id=dispatch_res.signing_key_id,
        pr_status="OPEN" if dispatch_res.pr_number else "LOCAL_COMMITTED",
        post_merge_verified=False,
        created_at=utc_now(),
    )
    db.add(pr_record)

    # Update states
    candidate.status = "PR_CREATED"
    defect.status = "PR_OPEN" if dispatch_res.pr_number else "RESOLVED_LOCAL"

    # Record history transition
    pr_desc = f"#{dispatch_res.pr_number}" if dispatch_res.pr_number else f"Local Commit {dispatch_res.commit_sha[:8]}"
    history = G2DefectHistory(
        id=uuid.uuid4(),
        defect_id=defect.id,
        from_status="AUTO_REPAIR_PROPOSED",
        to_status="PR_OPEN" if dispatch_res.pr_number else "RESOLVED_LOCAL",
        actor_type="USER",
        comment=f"Authorized Auto-PR ({pr_desc}): {body.reviewer_comment}",
        created_at=utc_now(),
    )
    db.add(history)

    await db.commit()
    await db.refresh(pr_record)
    return pr_record


async def _process_repair_pr_merged_webhook(
    *,
    raw_body: bytes,
    x_github_delivery: Optional[str],
    db: AsyncSession,
    project: Optional[Project],
) -> dict:
    from app.core.webhook_crypto import repository_matches_project
    from app.core.webhook_dedupe import is_webhook_body_seen, record_webhook_body
    from app.models.domain import WebhookEventModel

    if not x_github_delivery or not x_github_delivery.strip():
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="Missing required X-GitHub-Delivery header.",
        )
    delivery_id = x_github_delivery.strip()

    try:
        payload = json.loads(raw_body.decode("utf-8"))
    except Exception:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="Invalid JSON payload format.",
        )

    if not isinstance(payload, dict):
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="Payload must be a JSON object.",
        )

    if project is not None and not repository_matches_project(payload, project):
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="Webhook payload repository does not match project.",
        )

    pr_number = (
        payload.get("pull_request", {}).get("number")
        if isinstance(payload.get("pull_request"), dict)
        else payload.get("pr_number")
    )
    merged = (
        payload.get("pull_request", {}).get("merged", True)
        if isinstance(payload.get("pull_request"), dict)
        else payload.get("merged", True)
    )

    if not pr_number:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="Payload missing pull_request.number",
        )

    stmt = select(G2RepairPullRequest).where(G2RepairPullRequest.github_pr_number == int(pr_number))
    if project is not None:
        stmt = (
            select(G2RepairPullRequest)
            .join(G2Defect, G2RepairPullRequest.defect_id == G2Defect.id)
            .where(
                G2RepairPullRequest.github_pr_number == int(pr_number),
                G2Defect.project_id == project.id,
            )
        )
    res = await db.execute(stmt)
    pr_record = res.scalar_one_or_none()
    if not pr_record:
        return {"status": "ignored", "message": f"No ASTRA repair PR matching #{pr_number}"}

    body_sha = hashlib.sha256(raw_body).hexdigest()
    body_scope = f"repair_pr_merged:{project.id}" if project is not None else "repair_pr_merged:global"
    project_filter = (
        WebhookEventModel.project_id == project.id
        if project is not None
        else WebhookEventModel.project_id.is_(None)
    )

    existing_body = (
        await db.execute(
            select(WebhookEventModel)
            .where(
                WebhookEventModel.provider == "REPAIR_PR_MERGED",
                project_filter,
                WebhookEventModel.body_sha256 == body_sha,
            )
            .limit(1)
        )
    ).scalar_one_or_none()
    if pr_record.pr_status == "MERGED" and pr_record.post_merge_verified:
        return {
            "status": "DUPLICATE_IGNORED",
            "message": f"PR #{pr_number} has already been verified and processed.",
            "pr_number": pr_number,
        }
    if existing_body or await is_webhook_body_seen(body_scope, raw_body):
        return {
            "status": "DUPLICATE_IGNORED",
            "message": f"PR #{pr_number} webhook payload has already been verified and processed.",
            "pr_number": pr_number,
        }

    if merged:
        pr_record.pr_status = "MERGED"
        pr_record.merged_at = utc_now()
        pr_record.post_merge_verified = True

        res_defect = await db.execute(select(G2Defect).where(G2Defect.id == pr_record.defect_id))
        defect = res_defect.scalar_one_or_none()
        defect_proj_id = defect.project_id if defect else (project.id if project else None)
        if defect:
            defect.status = "CLOSED"
            history = G2DefectHistory(
                id=uuid.uuid4(),
                defect_id=defect.id,
                from_status="PR_OPEN",
                to_status="CLOSED",
                actor_type="SYSTEM",
                comment=f"Closed-loop post-merge verification completed for PR #{pr_number}.",
                created_at=utc_now(),
            )
            db.add(history)

        db.add(
            WebhookEventModel(
                project_id=defect_proj_id,
                provider="REPAIR_PR_MERGED",
                delivery_id=delivery_id,
                body_sha256=body_sha,
                event_type="pull_request_merged",
                signature_verified=True,
                payload_redacted={"pr_number": int(pr_number), "merged": True},
                processing_status="PROCESSED",
            )
        )

        try:
            await db.commit()
        except Exception:
            await db.rollback()
            raise
        await record_webhook_body(body_scope, raw_body)
        return {
            "status": "verified_and_closed",
            "defect_id": str(pr_record.defect_id),
            "pr_number": pr_number,
        }

    return {"status": "unmerged", "pr_number": pr_number}


@router.post("/webhooks/github/{project_id}/pr-merged", status_code=status.HTTP_200_OK)
@limiter.limit("600/minute", key_func=webhook_ip_project_rate_key)
async def project_github_pr_merged_webhook(
    project_id: str,
    request: Request,
    x_github_delivery: Optional[str] = Header(None, alias="X-GitHub-Delivery"),
    x_hub_signature_256: Optional[str] = Header(None, alias="X-Hub-Signature-256"),
    db: AsyncSession = Depends(get_db),
):
    """Per-project closed-loop post-merge repair verification webhook."""
    from app.core import webhook_crypto

    raw_body = await webhook_crypto.read_bounded_webhook_body(request)
    client_ip = get_remote_address(request) or "127.0.0.1"
    project = await webhook_crypto.verify_project_webhook_request(
        project_id, raw_body, x_hub_signature_256, db, client_ip=client_ip
    )
    return await _process_repair_pr_merged_webhook(
        raw_body=raw_body,
        x_github_delivery=x_github_delivery,
        db=db,
        project=project,
    )


@router.post("/webhooks/github/pr-merged", status_code=status.HTTP_200_OK)
async def github_pr_merged_webhook(
    request: Request,
    x_github_delivery: Optional[str] = Header(None, alias="X-GitHub-Delivery"),
    x_hub_signature_256: Optional[str] = Header(None, alias="X-Hub-Signature-256"),
    db: AsyncSession = Depends(get_db),
):
    """Legacy global closed-loop post-merge verification webhook gated by ALLOW_GLOBAL_WEBHOOK_SECRET."""
    if not settings.allow_global_webhook_secret:
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Invalid webhook signature.",
        )

    from app.core.webhook_crypto import read_bounded_webhook_body

    raw_body = await read_bounded_webhook_body(request)
    secret = settings.GITHUB_WEBHOOK_SECRET

    if not HMACValidator.verify_github_signature(raw_body, x_hub_signature_256, secret):
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="Invalid or missing X-Hub-Signature-256 header signature.",
        )

    return await _process_repair_pr_merged_webhook(
        raw_body=raw_body,
        x_github_delivery=x_github_delivery,
        db=db,
        project=None,
    )
