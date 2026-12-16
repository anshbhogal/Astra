"""
ASTRA Engine - Ephemeral Isolated Execution Sandbox Runner

Manages temporary Git worktrees and container sandboxes with network-deny policies,
read-only test mounts, resource quotas, and deterministic lifecycle cleanup.
"""

import asyncio
import fnmatch
import logging
import os
import shlex
import shutil
import signal
import tempfile
import uuid
from dataclasses import dataclass
from pathlib import Path
from typing import Dict, List, Optional, Tuple, Union

try:
    import resource
except ImportError:
    resource = None

from engine.execution.sandbox_client import SandboxClient, SandboxRequestError, SandboxUnavailableError
from engine.repair.patch_validator import PatchValidator

logger = logging.getLogger("astra.apr.sandbox_executor")
MAX_RO_OVERLAYS = 64
DEFAULT_MAX_BASE_TESTS_BYTES = 50 * 1024 * 1024
DEFAULT_MAX_WORKTREE_BYTES = 100 * 1024 * 1024
DEFAULT_MAX_WORKTREE_FILES = 5000


@dataclass
class ExecutionResult:
    exit_code: int
    passed: bool
    stdout: str
    stderr: str
    duration_ms: float
    timed_out: bool = False
    tampering_detected: bool = False


class SandboxExecutor:
    """Executes patched code in an ephemeral isolated sandbox."""

    def __init__(
        self,
        repo_path: str,
        base_commit_sha: str = "HEAD",
        timeout_seconds: int = 60,
        network_mode: str = "none",  # Default DENY
        cpu_quota: float = 1.0,
        memory_limit_mb: int = 512,
        pid_limit: int = 128,
        job_id: Optional[str] = None,
        max_worktree_bytes: int = DEFAULT_MAX_WORKTREE_BYTES,
        max_worktree_files: int = DEFAULT_MAX_WORKTREE_FILES,
        max_base_tests_bytes: int = DEFAULT_MAX_BASE_TESTS_BYTES,
    ):
        self.repo_path = repo_path
        self.base_commit_sha = base_commit_sha
        self.timeout_seconds = timeout_seconds
        self.network_mode = network_mode
        self.cpu_quota = max(0.1, min(2.0, float(cpu_quota)))
        self.memory_limit_mb = max(64, min(1024, int(memory_limit_mb)))
        self.pid_limit = max(16, min(256, int(pid_limit)))
        self.job_id = (job_id or uuid.uuid4().hex[:12]).replace("-", "_")
        self.max_worktree_bytes = max(1024, int(max_worktree_bytes))
        self.max_worktree_files = max(1, int(max_worktree_files))
        self.max_base_tests_bytes = max(1024, int(max_base_tests_bytes))

        self.job_root_dir: Optional[str] = None
        self.worktree_dir: Optional[str] = None
        self.base_tests_dir: Optional[str] = None
        self.junit_out_dir: Optional[str] = None
        self.ro_overlays: List[str] = []
        self.branch_name: Optional[str] = None
        self.is_git_worktree: bool = False
        self.uses_runner: bool = False
        self.trusted_repo_gitdir: Optional[str] = None
        self.trusted_worktree_gitdir: Optional[str] = None

    @staticmethod
    def _git_clean_env() -> Dict[str, str]:
        return {
            "PATH": os.environ.get("PATH", "/usr/local/bin:/usr/bin:/bin"),
            "LANG": os.environ.get("LANG", "C.UTF-8"),
            "GIT_CONFIG_NOSYSTEM": "1",
            "GIT_CONFIG_GLOBAL": "/dev/null" if os.name != "nt" else os.devnull,
            "GIT_TERMINAL_PROMPT": "0",
        }

    @staticmethod
    def _git_base_flags() -> List[str]:
        return [
            "git",
            "-c",
            "core.fsmonitor=false",
            "-c",
            "core.hooksPath=/dev/null",
            "-c",
            "protocol.ext.allow=never",
        ]

    def _worktree_git_cmd(self, *args: str) -> List[str]:
        if not self.trusted_worktree_gitdir or not self.worktree_dir:
            raise RuntimeError("Trusted APR worktree gitdir is not initialized.")
        return [
            *self._git_base_flags(),
            f"--git-dir={self.trusted_worktree_gitdir}",
            f"--work-tree={self.worktree_dir}",
            *args,
        ]

    @staticmethod
    def _unsafe_local_allowed() -> bool:
        env_name = (os.environ.get("ENVIRONMENT") or "development").strip().lower()
        return (
            os.environ.get("ASTRA_ALLOW_UNSAFE_LOCAL_EXECUTION") == "1"
            and env_name in {"development", "dev", "test", "local"}
        )

    def _build_scrubbed_env(self, env_vars: Optional[Dict[str, str]] = None) -> Dict[str, str]:
        """Build a minimal allowlisted subprocess environment (no host secrets)."""
        env: Dict[str, str] = {
            "PATH": os.environ.get("PATH", "/usr/local/bin:/usr/bin:/bin"),
            "LANG": os.environ.get("LANG", "C.UTF-8"),
        }
        python_paths: List[str] = []
        if self.worktree_dir:
            python_paths.append(self.worktree_dir)
        # Preserve only safe non-secret site-packages entries if configured, never backend /app/app unless needed?
        # Wait: worktree_dir alone lets target repo import its own modules cleanly.
        env["PYTHONPATH"] = os.pathsep.join(python_paths)
        if env_vars:
            for k, v in env_vars.items():
                if k in {"PYTHONPATH"} and v:
                    env[k] = f"{env[k]}{os.pathsep}{v}" if env.get(k) else v
                else:
                    env[k] = v
        return env

    def _make_preexec_fn(self, effective_timeout: int):
        """Return a POSIX preexec_fn that starts a session and sets resource limits."""
        cpu_limit = max(1, int(effective_timeout))
        mem_bytes = max(64, int(self.memory_limit_mb)) * 1024 * 1024
        pid_limit = max(16, int(self.pid_limit))

        def _preexec() -> None:
            if hasattr(os, "setsid"):
                os.setsid()
            if resource is None:
                return
            try:
                resource.setrlimit(resource.RLIMIT_CPU, (cpu_limit, cpu_limit + 2))
            except (ValueError, OSError):
                pass
            try:
                resource.setrlimit(resource.RLIMIT_AS, (mem_bytes, mem_bytes))
            except (ValueError, OSError):
                pass
            try:
                resource.setrlimit(resource.RLIMIT_NOFILE, (256, 256))
            except (ValueError, OSError):
                pass
            if hasattr(resource, "RLIMIT_NPROC"):
                try:
                    # Enforce conservative process bound only if higher than current user count won't block fork;
                    # kept optional if kernel returns EPERM/EAGAIN inside containers.
                    soft, hard = resource.getrlimit(resource.RLIMIT_NPROC)
                    bounded = min(hard, max(pid_limit, soft)) if hard > 0 else pid_limit
                    if bounded > 0:
                        resource.setrlimit(resource.RLIMIT_NPROC, (bounded, hard))
                except (ValueError, OSError):
                    pass

        return _preexec if os.name == "posix" else None

    async def __aenter__(self):
        """Creates ephemeral Git worktree under /app/scratch/apr/<job_id> for runner isolation."""
        self.branch_name = f"astra-sandbox-{uuid.uuid4().hex[:10]}"
        self.is_git_worktree = False
        self.ro_overlays = []

        scratch_base = Path(os.environ.get("ASTRA_SCRATCH_DIR", "/app/scratch"))
        if scratch_base.is_dir():
            apr_root = scratch_base / "apr" / self.job_id
            apr_root.mkdir(parents=True, exist_ok=True)
            self.job_root_dir = str(apr_root)
            self.worktree_dir = str(apr_root / "worktree")
            self.base_tests_dir = str(apr_root / "base_tests")
            self.junit_out_dir = str(apr_root / "junit_out")
            os.makedirs(self.base_tests_dir, exist_ok=True)
            os.makedirs(self.junit_out_dir, exist_ok=True)
            try:
                os.chmod(self.junit_out_dir, 0o777)
            except OSError:
                pass
            self.uses_runner = True
        else:
            self.job_root_dir = tempfile.mkdtemp(prefix="astra_apr_")
            self.worktree_dir = os.path.join(self.job_root_dir, "worktree")
            self.base_tests_dir = os.path.join(self.job_root_dir, "base_tests")
            self.junit_out_dir = os.path.join(self.job_root_dir, "junit_out")
            os.makedirs(self.base_tests_dir, exist_ok=True)
            os.makedirs(self.junit_out_dir, exist_ok=True)
            self.uses_runner = False

        # Resolve trusted repository gitdir and create worktree via pinned git flags (no shell)
        self.trusted_repo_gitdir = None
        self.trusted_worktree_gitdir = None
        repo_dot_git = Path(self.repo_path).resolve() / ".git"
        if repo_dot_git.is_dir():
            self.trusted_repo_gitdir = str(repo_dot_git)

        too_many_protected_err: Optional[RuntimeError] = None
        try:
            if not self.trusted_repo_gitdir:
                probe = await asyncio.create_subprocess_exec(
                    *self._git_base_flags(),
                    "-C",
                    self.repo_path,
                    "rev-parse",
                    "--git-dir",
                    env=self._git_clean_env(),
                    stdout=asyncio.subprocess.PIPE,
                    stderr=asyncio.subprocess.PIPE,
                )
                p_out, _ = await probe.communicate()
                if probe.returncode == 0 and p_out.decode("utf-8", errors="replace").strip():
                    raw_gd = Path(p_out.decode("utf-8", errors="replace").strip())
                    self.trusted_repo_gitdir = str(raw_gd if raw_gd.is_absolute() else (Path(self.repo_path) / raw_gd).resolve())

            wt_cmd = [*self._git_base_flags()]
            if self.trusted_repo_gitdir:
                wt_cmd.append(f"--git-dir={self.trusted_repo_gitdir}")
            wt_cmd.extend([
                "worktree",
                "add",
                "-b",
                self.branch_name,
                self.worktree_dir,
                self.base_commit_sha or "HEAD",
            ])
            proc = await asyncio.create_subprocess_exec(
                *wt_cmd,
                cwd=self.repo_path,
                env=self._git_clean_env(),
                stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.PIPE,
            )
            await proc.communicate()
            if proc.returncode == 0 and self.trusted_repo_gitdir:
                wt_dot_git = Path(self.worktree_dir) / ".git"
                gitdir_line = wt_dot_git.read_text(encoding="utf-8", errors="replace").strip()
                if not gitdir_line.startswith("gitdir:"):
                    raise RuntimeError("Invalid worktree .git pointer created.")
                wt_gd = Path(gitdir_line.split(":", 1)[1].strip())
                resolved_wt_gd = (wt_gd if wt_gd.is_absolute() else (Path(self.worktree_dir) / wt_gd)).resolve()
                trusted_worktrees_root = (Path(self.trusted_repo_gitdir).resolve() / "worktrees")
                if not resolved_wt_gd.is_relative_to(trusted_worktrees_root):
                    raise RuntimeError("Worktree gitdir escaped trusted repository .git/worktrees.")
                self.trusted_worktree_gitdir = str(resolved_wt_gd)
                self.is_git_worktree = True

                cfg_proc = await asyncio.create_subprocess_exec(
                    *self._worktree_git_cmd("config", "core.filemode", "false"),
                    env=self._git_clean_env(),
                    stdout=asyncio.subprocess.DEVNULL,
                    stderr=asyncio.subprocess.DEVNULL,
                )
                await cfg_proc.communicate()
                await self._snapshot_base_tests_and_configs()
            else:
                shutil.rmtree(self.worktree_dir, ignore_errors=True)
                shutil.copytree(self.repo_path, self.worktree_dir, ignore=shutil.ignore_patterns(".git"))
        except RuntimeError as exc:
            too_many_protected_err = exc
        except Exception:
            if not os.path.exists(self.worktree_dir):
                shutil.copytree(self.repo_path, self.worktree_dir, ignore=shutil.ignore_patterns(".git"))

        if too_many_protected_err is not None:
            await self.__aexit__(RuntimeError, too_many_protected_err, None)
            raise too_many_protected_err

        return self

    @staticmethod
    def _parse_nul_paths(raw: bytes) -> List[str]:
        return [
            item.replace("\\", "/")
            for item in raw.decode("utf-8", errors="replace").split("\x00")
            if item
        ]

    async def _snapshot_base_tests_and_configs(self) -> None:
        """Snapshot protected test directories whole and individual config files with size/mount caps."""
        if not self.worktree_dir or not self.base_tests_dir or not self.is_git_worktree:
            return
        proc_ls = await asyncio.create_subprocess_exec(
            *self._worktree_git_cmd("ls-tree", "-r", "-z", "--name-only", "HEAD"),
            env=self._git_clean_env(),
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
        )
        ls_out, _ = await proc_ls.communicate()
        if proc_ls.returncode != 0:
            return

        test_dir_names = {"test", "tests", "spec", "specs", "fixture", "fixtures"}
        top_level_benchmark_dirs = {"benchmark", "benchmarks"}
        all_files = self._parse_nul_paths(ls_out)

        dir_mounts_set = set()
        config_files: List[str] = []
        for rel in all_files:
            parts = [p for p in rel.split("/") if p]
            if not parts:
                continue
            matched_dir = None
            if len(parts) > 1 and parts[0].lower() in top_level_benchmark_dirs:
                matched_dir = parts[0]
            else:
                for idx, comp in enumerate(parts[:-1]):
                    if comp.lower() in test_dir_names:
                        matched_dir = "/".join(parts[: idx + 1])
                        break
            if matched_dir:
                dir_mounts_set.add(matched_dir)
            elif self._is_test_or_config_path(rel):
                config_files.append(rel)

        # Remove any nested directory already covered by an ancestor directory mount
        sorted_dirs = sorted(dir_mounts_set, key=lambda p: (len(p.split("/")), p))
        collapsed_dirs: List[str] = []
        for d in sorted_dirs:
            if not any(d == anc or d.startswith(anc + "/") for anc in collapsed_dirs):
                collapsed_dirs.append(d)

        filtered_configs = [
            f for f in sorted(set(config_files))
            if not any(f.startswith(d + "/") for d in collapsed_dirs)
        ]

        overlays = collapsed_dirs + filtered_configs
        if len(overlays) > MAX_RO_OVERLAYS:
            raise RuntimeError(
                f"Repository requires {len(overlays)} protected overlay mounts exceeding MAX_RO_OVERLAYS={MAX_RO_OVERLAYS}; failing loudly."
            )

        total_bytes = 0
        final_overlays: List[str] = []
        wt_root = Path(self.worktree_dir)
        bt_root = Path(self.base_tests_dir)

        for rel_dir in collapsed_dirs:
            src_dir = wt_root / rel_dir
            dst_dir = bt_root / rel_dir
            if src_dir.is_symlink() or not src_dir.is_dir():
                continue
            for cur_root, dirs, files in os.walk(src_dir, followlinks=False):
                cur_p = Path(cur_root)
                rel_sub = cur_p.relative_to(wt_root)
                (bt_root / rel_sub).mkdir(parents=True, exist_ok=True)
                # Refuse symlinks inside protected test directories
                dirs[:] = [d for d in sorted(dirs) if not (cur_p / d).is_symlink()]
                for fn in sorted(files):
                    sf = cur_p / fn
                    if sf.is_symlink() or not sf.is_file():
                        continue
                    total_bytes += sf.stat().st_size
                    if total_bytes > self.max_base_tests_bytes:
                        raise RuntimeError(
                            f"Protected test/config total size exceeds cap ({self.max_base_tests_bytes} bytes)."
                        )
                    shutil.copy2(sf, bt_root / rel_sub / fn)
            if dst_dir.exists():
                final_overlays.append(rel_dir)

        for rel in filtered_configs:
            src = wt_root / rel
            dst = bt_root / rel
            if src.is_file() and not src.is_symlink():
                total_bytes += src.stat().st_size
                if total_bytes > self.max_base_tests_bytes:
                    raise RuntimeError(
                        f"Protected test/config total size exceeds cap ({self.max_base_tests_bytes} bytes)."
                    )
                dst.parent.mkdir(parents=True, exist_ok=True)
                shutil.copy2(src, dst)
                final_overlays.append(rel)

        self.ro_overlays = final_overlays

    async def apply_patch(self, target_rel_path: str, diff_text: str) -> Tuple[bool, str]:
        """
        Applies unified diff cleanly to the worktree file.
        Returns (success, message).
        """
        if not self.worktree_dir:
            return False, "Sandbox worktree not initialized."

        worktree_root = Path(self.worktree_dir).resolve()
        candidate_path = (worktree_root / target_rel_path.lstrip("/\\"))
        try:
            resolved_target = candidate_path.resolve()
        except OSError as exc:
            return False, f"Invalid target path: {exc}"

        if not resolved_target.is_relative_to(worktree_root) or resolved_target == worktree_root:
            return False, f"Target path escapes sandbox worktree: {target_rel_path}"
        if candidate_path.is_symlink():
            return False, f"Refusing to patch symlink target: {target_rel_path}"

        if not resolved_target.exists():
            return False, f"Target file does not exist in worktree: {target_rel_path}"

        try:
            with open(resolved_target, "r", encoding="utf-8") as f:
                original_content = f.read()

            success, msg, patched_content = PatchValidator.apply_diff_to_source(
                original_content, diff_text
            )
            if not success or patched_content is None:
                return False, msg

            with open(resolved_target, "w", encoding="utf-8") as f:
                f.write(patched_content)

            return True, "Patch applied successfully."
        except Exception as e:
            return False, f"Exception while applying patch: {e}"

    async def get_changed_files(self) -> Tuple[bool, List[str]]:
        """Return (is_valid_git_repo, sorted list of all modified or untracked paths via -z NUL output)."""
        if not self.worktree_dir or not self.is_git_worktree or not self.trusted_worktree_gitdir:
            return False, []
        ok_lim, _ = await self.check_worktree_limits()
        if not ok_lim:
            return False, []
        try:
            proc_diff = await asyncio.create_subprocess_exec(
                *self._worktree_git_cmd("diff", "--name-only", "-z", "HEAD"),
                env=self._git_clean_env(),
                stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.PIPE,
            )
            stdout_d, _ = await proc_diff.communicate()
            if proc_diff.returncode != 0:
                return False, []

            proc_untracked = await asyncio.create_subprocess_exec(
                *self._worktree_git_cmd("ls-files", "--others", "--exclude-standard", "-z"),
                cwd=self.worktree_dir,
                env=self._git_clean_env(),
                stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.PIPE,
            )
            stdout_u, _ = await proc_untracked.communicate()
            if proc_untracked.returncode != 0:
                return False, []

            changed = set(self._parse_nul_paths(stdout_d)) | set(self._parse_nul_paths(stdout_u))
            return True, sorted(changed)
        except Exception:
            return False, []

    async def check_worktree_limits(self, max_walk_seconds: float = 5.0) -> Tuple[bool, str]:
        """Enforce post-command total size, file+directory count, and walk time caps inside worktree (excluding .git)."""
        import time as _time

        if not self.worktree_dir or not os.path.exists(self.worktree_dir):
            return False, "Worktree directory missing."
        total_bytes = 0
        total_entries = 0
        walk_start = _time.monotonic()
        root = Path(self.worktree_dir)
        for cur_root, dirs, files in os.walk(root, followlinks=False):
            if (_time.monotonic() - walk_start) > max_walk_seconds:
                return False, f"Anti-tampering violation: worktree walk timed out after {max_walk_seconds}s."
            kept_dirs = []
            for d in dirs:
                if d == ".git":
                    continue
                total_entries += 1
                if total_entries > self.max_worktree_files:
                    return False, f"Anti-tampering violation: worktree entry count exceeded cap ({total_entries} > {self.max_worktree_files})."
                if not (Path(cur_root) / d).is_symlink():
                    kept_dirs.append(d)
            dirs[:] = kept_dirs
            for fn in files:
                if (_time.monotonic() - walk_start) > max_walk_seconds:
                    return False, f"Anti-tampering violation: worktree walk timed out after {max_walk_seconds}s."
                fp = Path(cur_root) / fn
                total_entries += 1
                if total_entries > self.max_worktree_files:
                    return False, f"Anti-tampering violation: worktree entry count exceeded cap ({total_entries} > {self.max_worktree_files})."
                if not fp.is_symlink():
                    try:
                        total_bytes += fp.lstat().st_size
                    except OSError:
                        pass
                    if total_bytes > self.max_worktree_bytes:
                        return False, f"Anti-tampering violation: worktree total size exceeded cap ({total_bytes} > {self.max_worktree_bytes} bytes)."
        return True, ""

    async def restore_base_test_and_config_files(self) -> Tuple[bool, str]:
        """Restore test and pytest/build config files from base commit after verifying no symlinks in protected paths."""
        if not self.worktree_dir or not self.is_git_worktree or not self.trusted_worktree_gitdir:
            return False, "Sandbox is not backed by an isolated git worktree."
        ok_lim, lim_msg = await self.check_worktree_limits()
        if not ok_lim:
            return False, lim_msg
        try:
            proc_ls = await asyncio.create_subprocess_exec(
                *self._worktree_git_cmd("ls-tree", "-r", "-z", "--name-only", "HEAD"),
                env=self._git_clean_env(),
                stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.PIPE,
            )
            ls_out, ls_err = await proc_ls.communicate()
            if proc_ls.returncode != 0:
                return False, f"Failed to list base files: {ls_err.decode('utf-8', errors='replace')}"

            base_files = self._parse_nul_paths(ls_out)
            protected = [f for f in base_files if self._is_test_or_config_path(f)]
            wt_root = Path(self.worktree_dir)
            for rel in protected:
                cur = wt_root
                for comp in rel.split("/"):
                    if not comp:
                        continue
                    cur = cur / comp
                    if cur.is_symlink():
                        return False, f"Anti-tampering violation: symlink detected in protected path '{rel}'."
            if protected:
                proc_co = await asyncio.create_subprocess_exec(
                    *self._worktree_git_cmd("checkout", "HEAD", "--", *protected),
                    env=self._git_clean_env(),
                    stdout=asyncio.subprocess.PIPE,
                    stderr=asyncio.subprocess.PIPE,
                )
                _, co_err = await proc_co.communicate()
                if proc_co.returncode != 0:
                    return False, f"Failed to restore base test/config files: {co_err.decode('utf-8', errors='replace')}"
            return True, "Restored base test and configuration files."
        except Exception as exc:
            return False, f"Error restoring base test/config files: {exc}"

    @staticmethod
    def _is_test_or_config_path(rel_path: str) -> bool:
        norm = rel_path.replace("\\", "/").lstrip("/")
        parts = [p.lower() for p in norm.split("/") if p]
        if not parts:
            return False
        base = parts[-1]
        if base in {"conftest.py", "pytest.ini", "tox.ini", "setup.cfg", "pyproject.toml", "makefile", "sitecustomize.py", "usercustomize.py"}:
            return True
        if base.endswith(".pth") or (base.startswith("requirements") and base.endswith(".txt")):
            return True
        if fnmatch.fnmatch(base, "test_*.py") or fnmatch.fnmatch(base, "*_test.py"):
            return True
        if len(parts) > 1 and parts[0] in {"benchmark", "benchmarks"}:
            return True
        if any(p in {"test", "tests", "spec", "specs", "fixture", "fixtures"} for p in parts[:-1]):
            return True
        return False

    async def run_test_command(
        self,
        command: Union[str, List[str]],
        env_vars: Optional[Dict[str, str]] = None,
        timeout_seconds: Optional[int] = None,
    ) -> ExecutionResult:
        """
        Executes test command within the sandbox workspace via create_subprocess_exec
        with a scrubbed environment, resource limits, and strict timeout.
        """
        if not self.worktree_dir:
            return ExecutionResult(
                exit_code=-1,
                passed=False,
                stdout="",
                stderr="Sandbox not initialized.",
                duration_ms=0.0,
            )

        if isinstance(command, str):
            try:
                argv = shlex.split(command)
            except ValueError as exc:
                return ExecutionResult(
                    exit_code=-1,
                    passed=False,
                    stdout="",
                    stderr=f"Invalid command syntax: {exc}",
                    duration_ms=0.0,
                )
        else:
            argv = list(command)

        if not argv:
            return ExecutionResult(
                exit_code=-1,
                passed=False,
                stdout="",
                stderr="Empty test command.",
                duration_ms=0.0,
            )

        effective_timeout = timeout_seconds if timeout_seconds is not None else self.timeout_seconds

        if self.uses_runner:
            container_argv = list(argv)
            if self.junit_out_dir:
                host_junit_prefix = self.junit_out_dir.replace("\\", "/").rstrip("/") + "/"
                mapped_argv: List[str] = []
                for tok in container_argv:
                    norm_tok = tok.replace("\\", "/")
                    if norm_tok.startswith(f"--junitxml={host_junit_prefix}"):
                        rel_xml = norm_tok[len(f"--junitxml={host_junit_prefix}"):]
                        mapped_argv.append(f"--junitxml=/junit_out/{rel_xml}")
                    else:
                        mapped_argv.append(tok)
                container_argv = mapped_argv

            runner_env: Dict[str, str] = {
                "PYTHONPATH": "/workspace",
                "PYTHONDONTWRITEBYTECODE": "1",
            }
            if env_vars:
                runner_env.update(env_vars)

            client = SandboxClient()
            apr_image = os.environ.get("APR_SANDBOX_IMAGE", "astra-sandbox_runner:latest")
            try:
                sb_res = await asyncio.to_thread(
                    client.execute,
                    command=container_argv,
                    workspace_path=self.worktree_dir,
                    timeout_seconds=effective_timeout,
                    environment=runner_env,
                    image=apr_image,
                    memory_limit_mb=self.memory_limit_mb,
                    pids_limit=self.pid_limit,
                    cpu_quota=self.cpu_quota,
                    workspace_writable=True,
                    overlay_root=self.base_tests_dir if self.ro_overlays else None,
                    ro_overlays=self.ro_overlays,
                    output_path=self.junit_out_dir,
                )
                return ExecutionResult(
                    exit_code=sb_res.exit_code,
                    passed=(sb_res.exit_code == 0 and not sb_res.timed_out),
                    stdout=sb_res.stdout,
                    stderr=sb_res.stderr,
                    duration_ms=sb_res.duration_ms,
                    timed_out=sb_res.timed_out,
                )
            except (SandboxUnavailableError, SandboxRequestError):
                if not self._unsafe_local_allowed():
                    raise
                logger.warning(
                    "SECURITY WARNING: sandbox_runner unavailable for APR; using unsafe host-process fallback under ASTRA_ALLOW_UNSAFE_LOCAL_EXECUTION=1."
                )
        elif not self._unsafe_local_allowed():
            raise SandboxUnavailableError("APR sandbox runner workspace (/app/scratch) is unavailable and unsafe local execution is disabled.")

        start_time = asyncio.get_event_loop().time()
        env = self._build_scrubbed_env(env_vars)
        proc = None

        try:
            proc = await asyncio.create_subprocess_exec(
                *argv,
                cwd=self.worktree_dir,
                stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.PIPE,
                env=env,
                preexec_fn=self._make_preexec_fn(effective_timeout),
            )

            stdout_bytes, stderr_bytes = await asyncio.wait_for(
                proc.communicate(),
                timeout=effective_timeout,
            )
            duration_ms = (asyncio.get_event_loop().time() - start_time) * 1000

            stdout_text = stdout_bytes.decode("utf-8", errors="replace")
            stderr_text = stderr_bytes.decode("utf-8", errors="replace")
            passed = (proc.returncode == 0)

            return ExecutionResult(
                exit_code=proc.returncode or 0,
                passed=passed,
                stdout=stdout_text,
                stderr=stderr_text,
                duration_ms=duration_ms,
                timed_out=False,
            )

        except asyncio.TimeoutError:
            duration_ms = (asyncio.get_event_loop().time() - start_time) * 1000
            if proc is not None:
                try:
                    if os.name == "posix" and proc.pid:
                        os.killpg(os.getpgid(proc.pid), signal.SIGKILL)
                    else:
                        proc.kill()
                except Exception:
                    try:
                        proc.kill()
                    except Exception:
                        pass
                try:
                    await proc.wait()
                except Exception:
                    pass
            return ExecutionResult(
                exit_code=-1,
                passed=False,
                stdout="",
                stderr=f"Test execution timed out after {effective_timeout} seconds.",
                duration_ms=duration_ms,
                timed_out=True,
            )
        except Exception as e:
            duration_ms = (asyncio.get_event_loop().time() - start_time) * 1000
            return ExecutionResult(
                exit_code=-1,
                passed=False,
                stdout="",
                stderr=f"Sandbox execution error: {e}",
                duration_ms=duration_ms,
            )

    async def __aexit__(self, exc_type, exc_val, exc_tb):
        """Cleans up worktree, git branch, and APR scratch workspace."""
        if self.worktree_dir and os.path.exists(self.worktree_dir):
            try:
                rm_cmd = [*self._git_base_flags()]
                if self.trusted_repo_gitdir:
                    rm_cmd.append(f"--git-dir={self.trusted_repo_gitdir}")
                rm_cmd.extend(["worktree", "remove", "--force", self.worktree_dir])
                proc = await asyncio.create_subprocess_exec(
                    *rm_cmd,
                    cwd=self.repo_path,
                    env=self._git_clean_env(),
                    stdout=asyncio.subprocess.DEVNULL,
                    stderr=asyncio.subprocess.DEVNULL,
                )
                await proc.communicate()
            except Exception:
                pass

            if self.branch_name:
                try:
                    br_cmd = [*self._git_base_flags()]
                    if self.trusted_repo_gitdir:
                        br_cmd.append(f"--git-dir={self.trusted_repo_gitdir}")
                    br_cmd.extend(["branch", "-D", self.branch_name])
                    proc_br = await asyncio.create_subprocess_exec(
                        *br_cmd,
                        cwd=self.repo_path,
                        env=self._git_clean_env(),
                        stdout=asyncio.subprocess.DEVNULL,
                        stderr=asyncio.subprocess.DEVNULL,
                    )
                    await proc_br.communicate()
                except Exception:
                    pass

            def _chmod_onerror(_fn, p, _exc_info):
                try:
                    os.chmod(p, 0o700)
                    _fn(p)
                except Exception:
                    pass

            shutil.rmtree(self.worktree_dir, onerror=_chmod_onerror)
        if self.job_root_dir and os.path.exists(self.job_root_dir):
            def _chmod_job_onerror(_fn, p, _exc_info):
                try:
                    os.chmod(p, 0o700)
                    _fn(p)
                except Exception:
                    pass

            shutil.rmtree(self.job_root_dir, onerror=_chmod_job_onerror)
        if self.uses_runner and self.job_root_dir and os.path.exists(self.job_root_dir):
            try:
                SandboxClient().cleanup_apr_scratch(self.job_id)
            except Exception as exc:
                logger.warning("Failed remote scratch cleanup for job %s: %s", self.job_id, exc)
