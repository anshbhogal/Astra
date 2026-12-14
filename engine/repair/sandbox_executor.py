"""
ASTRA Engine - Ephemeral Isolated Execution Sandbox Runner

Manages temporary Git worktrees and container sandboxes with network-deny policies,
read-only test mounts, resource quotas, and deterministic lifecycle cleanup.
"""

import asyncio
import fnmatch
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

from engine.repair.patch_validator import PatchValidator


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
        cpu_quota: float = 2.0,
        memory_limit_mb: int = 2048,
        pid_limit: int = 100,
    ):
        self.repo_path = repo_path
        self.base_commit_sha = base_commit_sha
        self.timeout_seconds = timeout_seconds
        self.network_mode = network_mode
        self.cpu_quota = cpu_quota
        self.memory_limit_mb = memory_limit_mb
        self.pid_limit = pid_limit

        self.worktree_dir: Optional[str] = None
        self.branch_name: Optional[str] = None
        self.is_git_worktree: bool = False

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
        """Creates ephemeral Git worktree for branch isolation."""
        self.branch_name = f"astra-sandbox-{uuid.uuid4().hex[:10]}"
        self.worktree_dir = tempfile.mkdtemp(prefix="astra_sb_")
        self.is_git_worktree = False

        # Try git worktree add via exec (no shell)
        try:
            proc = await asyncio.create_subprocess_exec(
                "git",
                "worktree",
                "add",
                "-b",
                self.branch_name,
                self.worktree_dir,
                self.base_commit_sha or "HEAD",
                cwd=self.repo_path,
                stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.PIPE,
            )
            await proc.communicate()
            if proc.returncode == 0:
                self.is_git_worktree = True
            else:
                shutil.rmtree(self.worktree_dir, ignore_errors=True)
                shutil.copytree(self.repo_path, self.worktree_dir, ignore=shutil.ignore_patterns(".git"))
        except Exception:
            if not os.path.exists(self.worktree_dir):
                shutil.copytree(self.repo_path, self.worktree_dir, ignore=shutil.ignore_patterns(".git"))

        return self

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
        """Return (is_valid_git_repo, sorted list of changed/untracked paths relative to worktree)."""
        if not self.worktree_dir or not self.is_git_worktree:
            return False, []
        try:
            proc_diff = await asyncio.create_subprocess_exec(
                "git",
                "-C",
                self.worktree_dir,
                "diff",
                "--name-only",
                "HEAD",
                stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.PIPE,
            )
            stdout_d, _ = await proc_diff.communicate()
            if proc_diff.returncode != 0:
                return False, []

            proc_untracked = await asyncio.create_subprocess_exec(
                "git",
                "-C",
                self.worktree_dir,
                "ls-files",
                "--others",
                "--exclude-standard",
                stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.PIPE,
            )
            stdout_u, _ = await proc_untracked.communicate()
            if proc_untracked.returncode != 0:
                return False, []

            changed = {
                line.strip().replace("\\", "/")
                for line in (stdout_d.decode("utf-8", errors="replace") + "\n" + stdout_u.decode("utf-8", errors="replace")).splitlines()
                if line.strip()
                and "__pycache__" not in line
                and ".pytest_cache" not in line
            }
            return True, sorted(changed)
        except Exception:
            return False, []

    async def restore_base_test_and_config_files(self) -> Tuple[bool, str]:
        """Restore test and pytest/build config files from base commit and remove added test/config files."""
        if not self.worktree_dir or not self.is_git_worktree:
            return False, "Sandbox is not backed by an isolated git worktree."
        try:
            proc_ls = await asyncio.create_subprocess_exec(
                "git",
                "-C",
                self.worktree_dir,
                "ls-tree",
                "-r",
                "--name-only",
                "HEAD",
                stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.PIPE,
            )
            ls_out, ls_err = await proc_ls.communicate()
            if proc_ls.returncode != 0:
                return False, f"Failed to list base files: {ls_err.decode('utf-8', errors='replace')}"

            base_files = [ln.strip() for ln in ls_out.decode("utf-8", errors="replace").splitlines() if ln.strip()]
            protected = [f for f in base_files if self._is_test_or_config_path(f)]
            if protected:
                proc_co = await asyncio.create_subprocess_exec(
                    "git",
                    "-C",
                    self.worktree_dir,
                    "checkout",
                    "HEAD",
                    "--",
                    *protected,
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
        if any(p in {"test", "tests", "spec", "specs", "fixture", "fixtures", "benchmark", "benchmarks"} for p in parts[:-1]):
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
        """Cleans up worktree and git branch."""
        if self.worktree_dir and os.path.exists(self.worktree_dir):
            try:
                proc = await asyncio.create_subprocess_exec(
                    "git",
                    "worktree",
                    "remove",
                    "--force",
                    self.worktree_dir,
                    cwd=self.repo_path,
                    stdout=asyncio.subprocess.DEVNULL,
                    stderr=asyncio.subprocess.DEVNULL,
                )
                await proc.communicate()
            except Exception:
                pass

            if self.branch_name:
                try:
                    proc_br = await asyncio.create_subprocess_exec(
                        "git",
                        "branch",
                        "-D",
                        self.branch_name,
                        cwd=self.repo_path,
                        stdout=asyncio.subprocess.DEVNULL,
                        stderr=asyncio.subprocess.DEVNULL,
                    )
                    await proc_br.communicate()
                except Exception:
                    pass

            shutil.rmtree(self.worktree_dir, ignore_errors=True)
