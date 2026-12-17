import asyncio
import mimetypes
import os
import re
import shutil
import subprocess
import time
import uuid
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Dict, List, Optional

from fastapi import APIRouter, Depends, HTTPException, status, Query, Request
from pydantic import BaseModel, Field
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy import select

from app.db.session import get_db
from app.models.domain import User, UserRole, Project, ProjectMember, FailureAnalysisModel
from app.core.permissions import require_project_access
from app.core.security import get_current_user
from app.core.rate_limit import limiter
from app.services.project_service import get_project_by_id

router = APIRouter(prefix="/projects/{project_id}/code", tags=["Code Studio / IDE"])

IGNORED_DIRS = {".git", "__pycache__", ".pytest_cache", ".venv", "venv", "node_modules", ".idea", ".vscode"}
IGNORED_FILES = {".DS_Store", "thumbs.db"}


class FileNode(BaseModel):
    name: str
    path: str
    type: str  # "file" | "directory"
    size: Optional[int] = None
    children: Optional[List["FileNode"]] = None


class FileContentResponse(BaseModel):
    path: str
    content: str
    language: str
    size: int
    modified_at: str


class SaveFileRequest(BaseModel):
    path: str
    content: str


class CreateNodeRequest(BaseModel):
    path: str
    is_directory: bool = False
    content: Optional[str] = ""


class TestRunResultResponse(BaseModel):
    status: str
    total_tests: int
    passed_tests: int
    failed_tests: int
    output: str
    duration_ms: float


class GitStatusResponse(BaseModel):
    branch: str
    is_clean: bool
    modified_files: List[str]
    untracked_files: List[str]
    staged_files: List[str]


class GitCommitRequest(BaseModel):
    message: str = Field(..., min_length=1, max_length=500)
    files: Optional[List[str]] = None


class GitCommitResponse(BaseModel):
    commit_sha: str
    branch: str
    message: str
    author_name: str
    author_email: str
    committed_at: str
    files_changed: int


class GitBranchRequest(BaseModel):
    branch_name: str = Field(..., min_length=1, max_length=100)
    create_and_checkout: bool = True


class GitBranchResponse(BaseModel):
    current_branch: str
    branches: List[str]


class GitDiffResponse(BaseModel):
    diff: str
    files_changed: List[str]


def detect_language(file_path: str) -> str:
    ext = os.path.splitext(file_path)[1].lower()
    mapping = {
        ".py": "python",
        ".js": "javascript",
        ".jsx": "javascript",
        ".ts": "typescript",
        ".tsx": "typescript",
        ".json": "json",
        ".md": "markdown",
        ".html": "html",
        ".css": "css",
        ".scss": "scss",
        ".sh": "shell",
        ".yaml": "yaml",
        ".yml": "yaml",
        ".sql": "sql",
        ".xml": "xml",
        ".toml": "toml",
        ".ini": "ini",
        ".env": "shell",
        ".dockerfile": "dockerfile",
    }
    if os.path.basename(file_path).lower() == "dockerfile":
        return "dockerfile"
    return mapping.get(ext, "plaintext")


_FORBIDDEN_GIT_NAMES = frozenset({".git", ".gitmodules", ".gitattributes"})
_WINDOWS_RESERVED_NAMES = frozenset({
    "con", "prn", "aux", "nul",
    *(f"com{i}" for i in range(1, 10)),
    *(f"lpt{i}" for i in range(1, 10)),
})
_BRANCH_NAME_RE = re.compile(r"^[A-Za-z0-9._/-]{1,100}$")


def _clean_git_env() -> Dict[str, str]:
    return {
        "PATH": os.environ.get("PATH", "/usr/local/bin:/usr/bin:/bin"),
        "LANG": os.environ.get("LANG", "C.UTF-8"),
        "GIT_CONFIG_NOSYSTEM": "1",
        "GIT_CONFIG_GLOBAL": os.devnull,
        "GIT_TERMINAL_PROMPT": "0",
    }


def _run_safe_git(ws_dir: Path, *git_args: str, check: bool = True) -> subprocess.CompletedProcess:
    cmd = [
        "git",
        "-c", "core.hooksPath=/dev/null",
        "-c", "core.fsmonitor=false",
        "-c", "protocol.ext.allow=never",
        "-C", str(ws_dir),
        *git_args,
    ]
    return subprocess.run(cmd, env=_clean_git_env(), capture_output=True, text=True, check=check)


def _validate_git_branch(ws_dir: Path, branch_name: str) -> str:
    b = (branch_name or "").strip()
    if (
        not b
        or b.startswith("-")
        or ".." in b
        or "//" in b
        or b.startswith("/")
        or b.endswith("/")
        or b.endswith(".")
        or b.endswith(".lock")
        or not _BRANCH_NAME_RE.match(b)
    ):
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="Invalid Git branch name.",
        )
    chk = subprocess.run(
        ["git", "check-ref-format", "--branch", b],
        env=_clean_git_env(),
        capture_output=True,
        text=True,
        check=False,
    )
    if chk.returncode != 0:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="Invalid Git branch name format.",
        )
    return b


def safe_resolve(base_dir: Path, rel_path: str) -> Path:
    if not rel_path or "\x00" in rel_path:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="Forbidden: invalid path syntax or null byte detected."
        )
    if os.name != "nt" and "\\" in rel_path:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="Forbidden: backslashes are not allowed in workspace paths."
        )

    base_real = os.path.realpath(str(base_dir))
    normalized = rel_path.replace("\\", "/").lstrip("/")
    if not normalized:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="Forbidden: invalid empty workspace path."
        )

    parts = [p for p in normalized.split("/") if p]
    for seg in parts:
        seg_low = seg.lower()
        if seg == "..":
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail="Forbidden: path escapes project workspace."
            )
        if seg_low in _FORBIDDEN_GIT_NAMES:
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail="Forbidden: access to internal Git metadata is blocked."
            )
        stem = seg_low.split(".", 1)[0]
        if stem in _WINDOWS_RESERVED_NAMES:
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail="Forbidden: reserved device filename rejected."
            )

    # Check every existing intermediate/leaf component via realpath against symlinks escaping base_dir
    cur = Path(base_real)
    for seg in parts:
        cur = cur / seg
        if os.path.lexists(str(cur)):
            cur_real = os.path.realpath(str(cur))
            try:
                if not Path(cur_real).is_relative_to(Path(base_real)):
                    raise HTTPException(
                        status_code=status.HTTP_400_BAD_REQUEST,
                        detail="Forbidden: path escapes project workspace."
                    )
            except AttributeError:
                if cur_real != base_real and not cur_real.startswith(base_real + os.sep):
                    raise HTTPException(
                        status_code=status.HTTP_400_BAD_REQUEST,
                        detail="Forbidden: path escapes project workspace."
                    )

    resolved = (Path(base_real) / Path(*parts)).resolve()
    try:
        if not resolved.is_relative_to(Path(base_real)):
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail="Forbidden: path escapes project workspace."
            )
    except AttributeError:
        if str(resolved) != base_real and not str(resolved).startswith(base_real + os.sep):
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail="Forbidden: path escapes project workspace."
            )

    return resolved


def _ensure_git_repo(ws_dir: Path, default_branch: str = "main") -> None:
    """Initialize and stage a scratch workspace safely using scrubbed _run_safe_git (never GitPython)."""
    probe = _run_safe_git(ws_dir, "rev-parse", "--is-inside-work-tree", check=False)
    if probe.returncode == 0 and probe.stdout.strip() == "true":
        return

    init_res = _run_safe_git(ws_dir, "init", "-b", default_branch, check=False)
    if init_res.returncode != 0:
        _run_safe_git(ws_dir, "init")
        _run_safe_git(ws_dir, "checkout", "-B", default_branch, check=False)
    _run_safe_git(ws_dir, "config", "--local", "user.name", "ASTRA Developer", check=False)
    _run_safe_git(ws_dir, "config", "--local", "user.email", "dev@astra.local", check=False)

    entries = [e for e in ws_dir.iterdir() if e.name != ".git"]
    if entries:
        _run_safe_git(ws_dir, "add", "-A")
        st = _run_safe_git(ws_dir, "status", "--porcelain", check=False)
        if (st.stdout or "").strip():
            _run_safe_git(
                ws_dir,
                "-c", "user.name=ASTRA Developer",
                "-c", "user.email=dev@astra.local",
                "commit", "-m", "Initial repository scaffold",
                "--author=ASTRA Developer <dev@astra.local>",
            )


def _git_current_branch(ws_dir: Path, fallback: str = "HEAD") -> str:
    res = _run_safe_git(ws_dir, "rev-parse", "--abbrev-ref", "HEAD", check=False)
    branch = (res.stdout or "").strip() if res.returncode == 0 else ""
    if not branch or branch == "HEAD":
        sym = _run_safe_git(ws_dir, "symbolic-ref", "--short", "HEAD", check=False)
        if sym.returncode == 0 and (sym.stdout or "").strip():
            return sym.stdout.strip()
        return fallback
    return branch


def _git_local_branches(ws_dir: Path) -> List[str]:
    res = _run_safe_git(ws_dir, "for-each-ref", "--format=%(refname:short)", "refs/heads", check=False)
    if res.returncode != 0:
        return []
    return [line.strip() for line in (res.stdout or "").splitlines() if line.strip()]


def ensure_workspace(project: Project) -> Path:
    candidates = [
        Path(f"/app/scratch/{project.id}"),
        Path(f"/app/workspaces/{project.id}/repository"),
    ]
    if "lecturerag" in project.repository_url.lower():
        candidates.append(Path("/app/scratch/lecturerag"))

    for c in candidates:
        if c.exists() and any(c.iterdir()):
            _ensure_git_repo(c, project.default_branch)
            return c

    # Clone or scaffold
    scratch_dir = Path(f"/app/scratch/{project.id}")
    scratch_dir.mkdir(parents=True, exist_ok=True)
    try:
        from engine.analyzer.repo_cloner import GitRepoCloner
        from app.core.webhook_crypto import decrypt_repo_access_token
        cloner = GitRepoCloner()
        repo_token = decrypt_repo_access_token(project.repo_access_token_encrypted)
        clone_kwargs: Dict[str, Any] = {"branch": project.default_branch}
        if repo_token:
            clone_kwargs["access_token"] = repo_token
        cloner.clone(
            project.repository_url,
            scratch_dir,
            **clone_kwargs,
        )
        _ensure_git_repo(scratch_dir, project.default_branch)
        return scratch_dir
    except Exception:
        # If clone fails (e.g. offline dummy git URL), create standard scaffold
        scratch_dir.mkdir(parents=True, exist_ok=True)
        readme = scratch_dir / "README.md"
        if not readme.exists():
            from engine.analyzer.repo_cloner import redact_url
            readme.write_text(
                f"# {project.name}\n\n"
                f"Repository: {redact_url(project.repository_url)}\n"
                f"Framework: {project.language_framework.value}\n\n"
                f"Welcome to Astra Code Studio! Edit files or add tests here.\n",
                encoding="utf-8"
            )
        main_py = scratch_dir / "main.py"
        if not main_py.exists():
            main_py.write_text(
                '"""Main service module for ' + project.name + '"""\n\n'
                'def add(a: int, b: int) -> int:\n'
                '    """Calculates sum of two numbers."""\n'
                '    return a + b\n\n'
                'def authenticate(user_token: str) -> bool:\n'
                '    """Authenticates API request token."""\n'
                '    if not user_token:\n'
                '        return False\n'
                '    return len(user_token) >= 10\n',
                encoding="utf-8"
            )
        _ensure_git_repo(scratch_dir, project.default_branch)
        return scratch_dir


def build_tree(base_dir: Path, current_dir: Path, max_depth: int = 5, current_depth: int = 0) -> List[FileNode]:
    if current_depth > max_depth:
        return []

    nodes: List[FileNode] = []
    try:
        entries = sorted(list(current_dir.iterdir()), key=lambda p: (not p.is_dir(), p.name.lower()))
    except (PermissionError, FileNotFoundError):
        return []

    for entry in entries:
        if entry.is_dir():
            if entry.name in IGNORED_DIRS:
                continue
            rel = str(entry.relative_to(base_dir)).replace("\\", "/")
            children = build_tree(base_dir, entry, max_depth, current_depth + 1)
            nodes.append(FileNode(
                name=entry.name,
                path=rel,
                type="directory",
                children=children
            ))
        elif entry.is_file():
            if entry.name in IGNORED_FILES:
                continue
            rel = str(entry.relative_to(base_dir)).replace("\\", "/")
            size = entry.stat().st_size if entry.exists() else 0
            nodes.append(FileNode(
                name=entry.name,
                path=rel,
                type="file",
                size=size
            ))
    return nodes


@router.get("/tree")
async def get_project_file_tree(
    project_id: uuid.UUID,
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(get_current_user)
):
    """Retrieve full file tree of the project repository for the IDE file explorer."""
    project = await get_project_by_id(db, project_id, current_user)
    ws_dir = ensure_workspace(project)
    tree = build_tree(ws_dir, ws_dir)
    return {
        "project_id": str(project.id),
        "project_name": project.name,
        "default_branch": project.default_branch,
        "tree": tree
    }


@router.get("/file", response_model=FileContentResponse)
async def get_file_content(
    project_id: uuid.UUID,
    path: Optional[str] = Query(None, description="Relative file path"),
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(get_current_user)
):
    """Read file content to display in Monaco code editor."""
    project = await get_project_by_id(db, project_id, current_user)
    if not path:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail="Path parameter is required.")
    ws_dir = ensure_workspace(project)
    file_path = safe_resolve(ws_dir, path)

    if not file_path.is_file():
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail=f"File '{path}' not found.")

    try:
        content = file_path.read_text(encoding="utf-8", errors="replace")
    except Exception as exc:
        raise HTTPException(status_code=status.HTTP_500_INTERNAL_SERVER_ERROR, detail=f"Failed to read file: {exc}")

    stat = file_path.stat()
    return FileContentResponse(
        path=path,
        content=content,
        language=detect_language(path),
        size=stat.st_size,
        modified_at=datetime.fromtimestamp(stat.st_mtime, timezone.utc).isoformat()
    )


@router.put("/file")
async def save_file_content(
    project_id: uuid.UUID,
    payload: SaveFileRequest,
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(get_current_user),
    project: Project = require_project_access(allowed_roles=[UserRole.ADMIN, UserRole.DEVELOPER]),
):
    """Save modifications to a code file (Developer & Admin only)."""
    ws_dir = ensure_workspace(project)
    file_path = safe_resolve(ws_dir, payload.path)

    try:
        file_path.parent.mkdir(parents=True, exist_ok=True)
        file_path.write_text(payload.content, encoding="utf-8")
    except Exception as exc:
        raise HTTPException(status_code=status.HTTP_500_INTERNAL_SERVER_ERROR, detail=f"Failed to write file: {exc}")

    return {
        "status": "SAVED",
        "path": payload.path,
        "saved_at": datetime.now(timezone.utc).isoformat(),
        "size": len(payload.content.encode("utf-8"))
    }


@router.post("/file", status_code=status.HTTP_201_CREATED)
async def create_file_or_dir(
    project_id: uuid.UUID,
    payload: CreateNodeRequest,
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(get_current_user),
    project: Project = require_project_access(allowed_roles=[UserRole.ADMIN, UserRole.DEVELOPER]),
):
    """Create a new file or directory in the workspace (Developer & Admin only)."""
    ws_dir = ensure_workspace(project)
    target_path = safe_resolve(ws_dir, payload.path)

    if target_path.exists():
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail=f"Item '{payload.path}' already exists.")

    try:
        if payload.is_directory:
            target_path.mkdir(parents=True, exist_ok=True)
        else:
            target_path.parent.mkdir(parents=True, exist_ok=True)
            target_path.write_text(payload.content or "", encoding="utf-8")
    except Exception as exc:
        raise HTTPException(status_code=status.HTTP_500_INTERNAL_SERVER_ERROR, detail=f"Failed to create: {exc}")

    return {"status": "CREATED", "path": payload.path}


@router.delete("/file")
async def delete_file_or_dir(
    project_id: uuid.UUID,
    path: str = Query(...),
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(get_current_user),
    project: Project = require_project_access(allowed_roles=[UserRole.ADMIN, UserRole.DEVELOPER]),
):
    """Delete a file or directory from the workspace (Developer & Admin only)."""
    ws_dir = ensure_workspace(project)
    target_path = safe_resolve(ws_dir, path)

    if not target_path.exists():
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Path does not exist.")

    try:
        if target_path.is_dir():
            shutil.rmtree(target_path)
        else:
            target_path.unlink()
    except Exception as exc:
        raise HTTPException(status_code=status.HTTP_500_INTERNAL_SERVER_ERROR, detail=f"Failed to delete: {exc}")

    return {"status": "DELETED", "path": path}


@router.post("/run-tests", response_model=TestRunResultResponse)
@limiter.limit("10/hour")
async def run_developer_tests(
    request: Request,
    project_id: uuid.UUID,
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(get_current_user),
    project: Project = require_project_access(allowed_roles=[UserRole.ADMIN, UserRole.DEVELOPER, UserRole.TESTER]),
):
    """Execute unit tests on the developer's working directory so they can test their bug fix."""
    ws_dir = ensure_workspace(project)

    from engine.analyzer.function_extractor import FunctionExtractor
    from engine.execution.unit_test_executor import UnitTestExecutor
    from engine.execution.sandbox_client import SandboxRequestError, SandboxUnavailableError
    from app.models.domain import TestSuite
    import hashlib
    import time

    start_time = time.time()
    existing_suite = (
        await db.execute(
            select(TestSuite).where(
                TestSuite.project_id == project.id,
                TestSuite.name == "Multi-Layer Unit Test Suite",
            )
        )
    ).scalar_one_or_none()
    gen_path = ws_dir / "tests" / "generated" / "astra" / "test_unit_astra.py"
    reuse_existing = False
    if gen_path.is_file():
        stored_sha = existing_suite.generated_test_sha256 if existing_suite else None
        actual_sha = hashlib.sha256(gen_path.read_bytes()).hexdigest()
        if not stored_sha or actual_sha != stored_sha:
            reuse_existing = True

    def _sync_extract_and_execute():
        extracted = FunctionExtractor.extract_from_directory(str(ws_dir))
        if not extracted:
            return None, []
        res = UnitTestExecutor.execute_for_repo(
            str(ws_dir),
            extracted,
            reuse_existing_test_file=reuse_existing,
        )
        return res, extracted

    try:
        exec_result, contracts = await asyncio.wait_for(
            asyncio.to_thread(_sync_extract_and_execute),
            timeout=30.0
        )

        if not contracts or exec_result is None:
            return TestRunResultResponse(
                status="NO_TESTS_FOUND",
                total_tests=0,
                passed_tests=0,
                failed_tests=0,
                output="No callable functions discovered in this repository.",
                duration_ms=round((time.time() - start_time) * 1000, 2)
            )

        duration_ms = round((time.time() - start_time) * 1000, 2)

        cov_label = (
            f"{exec_result.line_coverage_percent:.1f}%"
            if exec_result.line_coverage_percent is not None
            else "N/A"
        )
        output_lines = [
            f"=== Astra Developer Test Runner ===",
            f"Target Directory: {ws_dir}",
            f"Discovered Functions: {len(contracts)}",
            f"Total Executed Tests: {exec_result.total_tests}",
            f"Passed Tests: {exec_result.passed_tests}",
            f"Failed Tests: {exec_result.failed_tests}",
            f"Skipped Generation: {exec_result.skipped_generation_count}",
            f"Pass Rate: {exec_result.pass_rate:.1f}%",
            f"Line Coverage: {cov_label}",
            f"Duration: {duration_ms}ms\n"
        ]

        for tr in exec_result.test_results:
            status_tag = "[PASS]" if tr.status == "PASSED" else "[FAIL]"
            output_lines.append(f"{status_tag} {tr.test_case_id} ({tr.execution_time_ms}ms)")
            if tr.status != "PASSED" and tr.error_message:
                output_lines.append(f"    Error: {tr.error_message}")

        return TestRunResultResponse(
            status="PASSED" if exec_result.failed_tests == 0 else "FAILED",
            total_tests=exec_result.total_tests,
            passed_tests=exec_result.passed_tests,
            failed_tests=exec_result.failed_tests,
            output="\n".join(output_lines),
            duration_ms=duration_ms
        )
    except SandboxUnavailableError as exc:
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail=f"Sandbox runner unavailable: {exc}",
        ) from exc
    except SandboxRequestError as exc:
        raise HTTPException(
            status_code=status.HTTP_502_BAD_GATEWAY,
            detail=f"Sandbox runner rejected execution request: {exc}",
        ) from exc
    except HTTPException:
        raise
    except asyncio.TimeoutError:
        duration_ms = round((time.time() - start_time) * 1000, 2)
        return TestRunResultResponse(
            status="TIMEOUT",
            total_tests=0,
            passed_tests=0,
            failed_tests=1,
            output="Test execution exceeded maximum timeout of 30.0s.",
            duration_ms=duration_ms
        )
    except Exception as exc:
        return TestRunResultResponse(
            status="ERROR",
            total_tests=0,
            passed_tests=0,
            failed_tests=1,
            output=f"Test runner error: {str(exc)}",
            duration_ms=round((time.time() - start_time) * 1000, 2)
        )


@router.get("/defects")
async def get_editor_defects(
    project_id: uuid.UUID,
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(get_current_user)
):
    """Retrieve defect locations so developer can click directly into the failing file & line from the editor."""
    project = await get_project_by_id(db, project_id, current_user)
    stmt = (
        select(FailureAnalysisModel)
        .where(FailureAnalysisModel.project_id == project_id)
        .order_by(FailureAnalysisModel.created_at.desc())
    )
    defects = (await db.execute(stmt)).scalars().all()
    return [
        {
            "id": str(d.id),
            "summary": d.summary,
            "category": d.category,
            "status": d.status,
            "failing_file": d.failing_file,
            "failing_line": d.failing_line,
            "error_message": d.error_message,
            "defect_test_origin": getattr(d, "defect_test_origin", "USER") or "USER",
        }
        for d in defects
    ]


@router.get("/git/status", response_model=GitStatusResponse)
async def get_git_status(
    project_id: uuid.UUID,
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(get_current_user)
):
    """Retrieve git status of the project workspace."""
    project = await get_project_by_id(db, project_id, current_user)
    ws_dir = ensure_workspace(project)
    _ensure_git_repo(ws_dir, project.default_branch)

    current_branch = _git_current_branch(ws_dir, fallback="HEAD")
    porcelain = _run_safe_git(ws_dir, "status", "--porcelain=v1", check=False).stdout or ""
    modified: List[str] = []
    staged: List[str] = []
    untracked: List[str] = []
    for line in porcelain.splitlines():
        if len(line) < 4:
            continue
        x, y, rel = line[0], line[1], line[3:].strip()
        if x == "?" and y == "?":
            untracked.append(rel)
        else:
            if x not in (" ", "?"):
                staged.append(rel)
            if y not in (" ", "?"):
                modified.append(rel)

    is_clean = not bool(modified or staged or untracked)

    return GitStatusResponse(
        branch=current_branch,
        is_clean=is_clean,
        modified_files=modified,
        untracked_files=untracked,
        staged_files=staged
    )


@router.get("/git/diff", response_model=GitDiffResponse)
async def get_git_diff(
    project_id: uuid.UUID,
    path: Optional[str] = Query(None, description="Optional relative file path to diff"),
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(get_current_user)
):
    """Retrieve unified git diff for working tree or specific file."""
    project = await get_project_by_id(db, project_id, current_user)
    ws_dir = ensure_workspace(project)
    _ensure_git_repo(ws_dir, project.default_branch)

    files_changed: List[str] = []
    diff_text = ""

    try:
        if path:
            file_path = safe_resolve(ws_dir, path)
            rel_path = str(file_path.relative_to(ws_dir.resolve())).replace("\\", "/")
            diff_text = _run_safe_git(ws_dir, "diff", "HEAD", "--", rel_path).stdout
            if diff_text:
                files_changed = [rel_path]
        else:
            diff_text = _run_safe_git(ws_dir, "diff", "HEAD").stdout
            names_out = _run_safe_git(ws_dir, "diff", "--name-only", check=False).stdout or ""
            files_changed = [ln.strip() for ln in names_out.splitlines() if ln.strip()]
    except Exception:
        diff_text = _run_safe_git(ws_dir, "diff", check=False).stdout

    return GitDiffResponse(diff=diff_text, files_changed=files_changed)


@router.get("/git/branches", response_model=GitBranchResponse)
async def list_git_branches(
    project_id: uuid.UUID,
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(get_current_user)
):
    """List all local git branches in the workspace."""
    project = await get_project_by_id(db, project_id, current_user)
    ws_dir = ensure_workspace(project)
    _ensure_git_repo(ws_dir, project.default_branch)

    current_branch = _git_current_branch(ws_dir, fallback="HEAD")
    branches = _git_local_branches(ws_dir)
    if not branches and current_branch:
        branches = [current_branch]

    return GitBranchResponse(current_branch=current_branch, branches=branches)


@router.post("/git/branches", response_model=GitBranchResponse)
async def create_or_checkout_branch(
    project_id: uuid.UUID,
    payload: GitBranchRequest,
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(get_current_user),
    project: Project = require_project_access(allowed_roles=[UserRole.ADMIN, UserRole.DEVELOPER]),
):
    """Create or switch to a branch (Developer & Admin only)."""
    ws_dir = ensure_workspace(project)
    _ensure_git_repo(ws_dir, project.default_branch)

    branch_name = _validate_git_branch(ws_dir, payload.branch_name)

    try:
        existing_heads = _git_local_branches(ws_dir)
        if branch_name in existing_heads:
            _run_safe_git(ws_dir, "checkout", branch_name, "--")
        else:
            _run_safe_git(ws_dir, "checkout", "-b", branch_name)
    except subprocess.CalledProcessError as exc:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail=f"Failed to switch/create branch: {exc.stderr or exc}",
        )
    except Exception as exc:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail=f"Failed to switch/create branch: {exc}")

    current_branch = _git_current_branch(ws_dir, fallback=branch_name)
    branches = _git_local_branches(ws_dir)
    return GitBranchResponse(current_branch=current_branch, branches=branches)


@router.post("/git/commit", response_model=GitCommitResponse)
async def commit_changes(
    project_id: uuid.UUID,
    payload: GitCommitRequest,
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(get_current_user),
    project: Project = require_project_access(allowed_roles=[UserRole.ADMIN, UserRole.DEVELOPER]),
):
    """Commit changes to the workspace repository with authenticated author attribution (Developer & Admin only)."""
    ws_dir = ensure_workspace(project)
    _ensure_git_repo(ws_dir, project.default_branch)

    if payload.files:
        for f in payload.files:
            file_path = safe_resolve(ws_dir, f)
            rel_path = str(file_path.relative_to(ws_dir.resolve())).replace("\\", "/")
            _run_safe_git(ws_dir, "add", "--", rel_path)
    else:
        _run_safe_git(ws_dir, "add", "-A")

    st = _run_safe_git(ws_dir, "status", "--porcelain=v1", check=False)
    if not (st.stdout or "").strip():
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail="No changes to commit (working tree clean).")

    author_name = current_user.full_name or "ASTRA Developer"
    author_email = current_user.email or "dev@astra.local"

    try:
        _run_safe_git(
            ws_dir,
            "-c", f"user.name={author_name}",
            "-c", f"user.email={author_email}",
            "commit",
            "-m", payload.message,
            f"--author={author_name} <{author_email}>",
        )
        commit_sha = _run_safe_git(ws_dir, "rev-parse", "HEAD").stdout.strip()
        changed_out = _run_safe_git(ws_dir, "diff-tree", "--no-commit-id", "--name-only", "-r", "HEAD", check=False).stdout or ""
        files_changed = len([ln for ln in changed_out.splitlines() if ln.strip()])
    except Exception as exc:
        raise HTTPException(status_code=status.HTTP_500_INTERNAL_SERVER_ERROR, detail=f"Git commit failed: {exc}")

    current_branch = _git_current_branch(ws_dir, fallback="HEAD")

    return GitCommitResponse(
        commit_sha=commit_sha,
        branch=current_branch,
        message=payload.message.strip(),
        author_name=author_name,
        author_email=author_email,
        committed_at=datetime.now(timezone.utc).isoformat(),
        files_changed=files_changed,
    )
