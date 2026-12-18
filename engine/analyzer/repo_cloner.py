import base64
import os
import re
import shutil
import signal
import subprocess
import tempfile
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Optional
from urllib.parse import parse_qsl, urlencode, urlparse, urlunparse
import git

from engine.models.target_env import EnvironmentType, TargetEnvironmentConfig
from engine.security.ssrf_protector import SSRFProtector, SSRFValidationError


_SENSITIVE_QUERY_KEYS = frozenset({
    "token",
    "access_token",
    "oauth_token",
    "private_token",
    "secret",
    "password",
    "api_key",
    "apikey",
    "key",
    "auth",
})


def redact_url(text: str, extra_secrets: Optional[list[str]] = None) -> str:
    """Redact credentials (userinfo, secret query parameters, and explicit secrets) from strings."""
    if not text:
        return text

    def _clean_url_match(match: re.Match) -> str:
        raw = match.group(0)
        try:
            parsed = urlparse(raw)
        except Exception:
            return raw
        if not parsed.scheme or not parsed.netloc:
            return raw

        netloc = parsed.netloc
        if "@" in netloc:
            _, host_part = netloc.rsplit("@", 1)
            netloc = f"[REDACTED]@{host_part}"

        query = parsed.query
        if query:
            redacted_pairs = []
            for k, v in parse_qsl(query, keep_blank_values=True):
                if k.lower() in _SENSITIVE_QUERY_KEYS:
                    redacted_pairs.append((k, "[REDACTED]"))
                else:
                    redacted_pairs.append((k, v))
            query = urlencode(redacted_pairs)

        return urlunparse((parsed.scheme, netloc, parsed.path, parsed.params, query, parsed.fragment))

    cleaned = re.sub(r"https?://[^\s'\"<>]+|ssh://[^\s'\"<>]+|git://[^\s'\"<>]+", _clean_url_match, str(text))
    # Fallback userinfo scrub in case URL parser saw malformed input
    cleaned = re.sub(r"(?i)([a-z][a-z0-9+\-.]*://)[^\s/@'\"<>]+:[^\s/@'\"<>]+@", r"\1[REDACTED]@", cleaned)
    if extra_secrets:
        for sec in extra_secrets:
            if sec:
                cleaned = cleaned.replace(sec, "[REDACTED]")
    return cleaned


def normalize_clone_url(url: str) -> str:
    """Normalize allowlisted host repository URLs (github.com, gitlab.com, bitbucket.org) to .git form."""
    parsed = urlparse((url or "").strip())
    if parsed.scheme.lower() != "https" or not parsed.hostname:
        return url
    host_lower = parsed.hostname.lower().rstrip(".")
    if host_lower not in _get_allowed_repo_hosts():
        return url
    path = parsed.path.rstrip("/")
    if not path or path == "/" or path.lower().endswith(".git"):
        return urlunparse((parsed.scheme, parsed.netloc, path, parsed.params, parsed.query, "")) if parsed.path != path else url
    return urlunparse((parsed.scheme, parsed.netloc, f"{path}.git", parsed.params, parsed.query, ""))


def _get_allowed_repo_hosts() -> set[str]:
    raw = os.environ.get("ALLOWED_REPO_HOSTS", "github.com,gitlab.com,bitbucket.org")
    return {h.strip().lower().rstrip(".") for h in raw.split(",") if h.strip()}


def _allow_custom_repo_hosts() -> bool:
    return os.environ.get("ALLOW_CUSTOM_REPO_HOSTS", "").strip().lower() in {"1", "true", "yes"}


def validate_repository_url(url: str, *, allow_local_test_repo: bool = False) -> str:
    """Validate repository URL strictly against allowed hosts, HTTPS scheme, credentials, and SSRF rules."""
    if not url or not isinstance(url, str):
        raise ValueError("Repository URL must be a non-empty string.")
    cleaned = url.strip()
    if any(c in cleaned for c in ("\x00", "\r", "\n")):
        raise ValueError("Repository URL contains forbidden control characters.")
    if cleaned.startswith("-"):
        raise ValueError("Repository URL cannot start with '-'.")
    if cleaned.lower().startswith("ext::"):
        raise ValueError("Git ext:: transport is strictly forbidden.")

    if allow_local_test_repo:
        candidate = Path(cleaned)
        if candidate.exists() and candidate.is_dir():
            return str(candidate.resolve())

    parsed = urlparse(cleaned)
    scheme = parsed.scheme.lower()
    if allow_local_test_repo and scheme == "http" and (parsed.hostname or "").lower() in {"127.0.0.1", "localhost"}:
        return cleaned
    if scheme != "https":
        raise ValueError(
            "Only https:// repository URLs are permitted (file://, ssh://, git://, git@, and local paths are rejected)."
        )

    if parsed.username is not None or parsed.password is not None or "@" in (parsed.netloc or ""):
        raise ValueError(
            "Credentials embedded in repository URLs are forbidden; configure repository authentication via platform settings."
        )

    if parsed.query:
        for k, _ in parse_qsl(parsed.query, keep_blank_values=True):
            if k.lower() in _SENSITIVE_QUERY_KEYS:
                raise ValueError("Secret tokens in repository URL query parameters are forbidden.")

    hostname = (parsed.hostname or "").strip().lower().rstrip(".")
    if not hostname:
        raise ValueError("Invalid repository URL: missing hostname.")

    allowed_hosts = _get_allowed_repo_hosts()
    if hostname not in allowed_hosts:
        if not _allow_custom_repo_hosts():
            raise ValueError(
                f"Repository host '{hostname}' is not in ALLOWED_REPO_HOSTS ({', '.join(sorted(allowed_hosts))})."
            )
        try:
            SSRFProtector.validate_url(
                cleaned,
                TargetEnvironmentConfig(base_url=cleaned, environment_type=EnvironmentType.EXTERNAL),
            )
        except SSRFValidationError as exc:
            raise ValueError(f"Repository URL failed SSRF validation: {exc}") from exc

    return cleaned


def normalize_clone_url(url: str) -> str:
    """Normalize allowlisted host repository URLs (github.com, gitlab.com, bitbucket.org) to .git form."""
    parsed = urlparse((url or "").strip())
    if parsed.scheme.lower() != "https" or not parsed.hostname:
        return url
    host_lower = parsed.hostname.lower().rstrip(".")
    if host_lower not in _get_allowed_repo_hosts():
        return url
    path = parsed.path.rstrip("/")
    if not path or path == "/" or path.lower().endswith(".git"):
        return urlunparse((parsed.scheme, parsed.netloc, path, parsed.params, parsed.query, "")) if parsed.path != path else url
    return urlunparse((parsed.scheme, parsed.netloc, f"{path}.git", parsed.params, parsed.query, ""))


def _validate_branch_name(branch: Optional[str]) -> Optional[str]:
    if branch is None:
        return None
    b = branch.strip()
    if not b:
        return None
    if b.startswith("-") or ".." in b or any(c.isspace() for c in b) or "\x00" in b:
        raise ValueError("Invalid Git branch name.")
    if not re.match(r"^[A-Za-z0-9._/-]{1,100}$", b):
        raise ValueError("Invalid Git branch name.")
    return b


@dataclass
class CloneResult:
    repository_path: Path
    commit_sha: str
    branch: str
    remote_url: str


def build_git_basic_auth_header(host: str, access_token: str) -> str:
    """Build per-provider HTTP Basic Authorization header for Git HTTPS clones."""
    host_l = (host or "").strip().lower().rstrip(".")
    if host_l == "bitbucket.org" or "bitbucket" in host_l:
        username = "x-token-auth"
    elif host_l == "gitlab.com" or "gitlab" in host_l:
        username = "oauth2"
    else:
        # github.com and default generic provider Basic auth username
        username = "x-access-token"
    encoded = base64.b64encode(f"{username}:{access_token}".encode("utf-8")).decode("ascii")
    return f"Authorization: Basic {encoded}"


class GitRepoCloner:
    """Secure Git repository synchronization and workspace isolation engine."""

    def __init__(
        self,
        max_size_mb: int = 250,
        timeout_seconds: int = 120,
        allow_local_test_repo: bool = False,
    ):
        self.max_size_mb = max_size_mb
        self.timeout_seconds = timeout_seconds
        self.allow_local_test_repo = allow_local_test_repo

    @staticmethod
    def _dir_size_bytes(root: Path) -> int:
        total = 0
        for dirpath, _, filenames in os.walk(root, followlinks=False):
            for fname in filenames:
                fp = os.path.join(dirpath, fname)
                try:
                    if not os.path.islink(fp):
                        total += os.path.getsize(fp)
                except OSError:
                    pass
        return total

    @staticmethod
    def _git_objects_size_bytes(root: Path) -> int:
        objects_dir = root / ".git" / "objects"
        scan_root = objects_dir if objects_dir.is_dir() else root
        total = 0
        for dirpath, _, filenames in os.walk(scan_root, followlinks=False):
            for fname in filenames:
                fp = os.path.join(dirpath, fname)
                try:
                    if not os.path.islink(fp):
                        total += os.path.getsize(fp)
                except OSError:
                    pass
        return total

    @staticmethod
    def _kill_process_group(proc: subprocess.Popen) -> None:
        try:
            if os.name == "posix":
                os.killpg(os.getpgid(proc.pid), signal.SIGKILL)
                return
        except Exception:
            pass
        try:
            proc.kill()
        except Exception:
            pass

    def clone(
        self,
        repository_url: str,
        destination_dir: Path,
        branch: Optional[str] = None,
        access_token: Optional[str] = None,
    ) -> CloneResult:
        """Clone validated Git repository into isolated destination sandbox with timeout and size watchdog."""
        secret_list = None
        if access_token:
            secret_list = [access_token]
            parsed_sec = urlparse(repository_url or "")
            hdr_val = build_git_basic_auth_header(parsed_sec.hostname or "", access_token)
            b64_part = hdr_val.split("Basic ", 1)[-1]
            if b64_part:
                secret_list.append(b64_part)
        try:
            validated_url = validate_repository_url(
                repository_url, allow_local_test_repo=self.allow_local_test_repo
            )
        except ValueError as exc:
            raise RuntimeError(redact_url(str(exc), secret_list)) from exc

        if validated_url.lower().startswith("https://"):
            validated_url = normalize_clone_url(validated_url)

        clean_branch = _validate_branch_name(branch)

        if validated_url.lower().startswith("https://"):
            try:
                SSRFProtector.validate_url(
                    validated_url,
                    TargetEnvironmentConfig(base_url=validated_url, environment_type=EnvironmentType.EXTERNAL),
                )
            except SSRFValidationError as exc:
                raise RuntimeError(f"Repository URL blocked by SSRF policy: {redact_url(str(exc), secret_list)}") from exc

        destination_path = Path(destination_dir).resolve()
        if destination_path.exists():
            shutil.rmtree(destination_path, ignore_errors=True)
        destination_path.mkdir(parents=True, exist_ok=True)

        clone_env = {
            "PATH": os.environ.get("PATH", "/usr/local/bin:/usr/bin:/bin"),
            "LANG": os.environ.get("LANG", "C.UTF-8"),
            "GIT_TERMINAL_PROMPT": "0",
            "GIT_CONFIG_NOSYSTEM": "1",
            "GIT_CONFIG_GLOBAL": os.devnull,
        }
        if access_token:
            parsed_url = urlparse(validated_url)
            host_lower = (parsed_url.hostname or "").lower().rstrip(".")
            scheme_lower = parsed_url.scheme.lower()
            is_local_http = self.allow_local_test_repo and scheme_lower == "http" and host_lower in {"127.0.0.1", "localhost"}
            if not is_local_http and (scheme_lower != "https" or host_lower not in _get_allowed_repo_hosts()):
                raise RuntimeError("Repository access token is only permitted for HTTPS allowlisted hosts.")
            netloc_lower = (parsed_url.netloc or host_lower).lower()
            clone_env["GIT_CONFIG_COUNT"] = "1"
            clone_env["GIT_CONFIG_KEY_0"] = f"http.{scheme_lower}://{netloc_lower}/.extraheader"
            clone_env["GIT_CONFIG_VALUE_0"] = build_git_basic_auth_header(host_lower, access_token)
        if not self.allow_local_test_repo:
            clone_env["GIT_ALLOW_PROTOCOL"] = "https"
        else:
            clone_env["GIT_ALLOW_PROTOCOL"] = "http:https:file"
        if "GIT_SSL_CAINFO" in os.environ:
            clone_env["GIT_SSL_CAINFO"] = os.environ["GIT_SSL_CAINFO"]

        cmd = [
            "git",
            "-c", "protocol.ext.allow=never",
            "-c", "http.followRedirects=false",
            "-c", "core.hooksPath=/dev/null",
            "-c", "core.fsmonitor=false",
            "-c", "core.symlinks=false",
        ]
        if not self.allow_local_test_repo:
            cmd.extend(["-c", "protocol.file.allow=never"])
        cmd.extend(["clone", "--depth=1", "--single-branch"])
        if clean_branch:
            cmd.extend(["--branch", clean_branch])
        cmd.extend(["--", validated_url, str(destination_path)])

        max_bytes = self.max_size_mb * 1024 * 1024
        start_time = time.monotonic()
        last_size_check = start_time

        with (
            tempfile.TemporaryFile(mode="w+b") as out_tmp,
            tempfile.TemporaryFile(mode="w+b") as err_tmp,
        ):
            popen_kwargs: dict = {
                "env": clone_env,
                "stdout": out_tmp,
                "stderr": err_tmp,
            }
            if os.name == "posix":
                popen_kwargs["start_new_session"] = True

            proc = subprocess.Popen(cmd, **popen_kwargs)

            try:
                while proc.poll() is None:
                    now = time.monotonic()
                    if (now - start_time) > self.timeout_seconds:
                        self._kill_process_group(proc)
                        proc.wait(timeout=5)
                        shutil.rmtree(destination_path, ignore_errors=True)
                        raise RuntimeError(
                            f"Git clone timed out after {self.timeout_seconds}s for '{redact_url(validated_url, secret_list)}'."
                        )
                    if (now - last_size_check) >= 1.0:
                        last_size_check = now
                        if self._git_objects_size_bytes(destination_path) > max_bytes:
                            self._kill_process_group(proc)
                            proc.wait(timeout=5)
                            shutil.rmtree(destination_path, ignore_errors=True)
                            raise ValueError(
                                f"Repository size exceeds maximum limit ({self.max_size_mb} MB)."
                            )
                    time.sleep(0.15)
            except Exception:
                if proc.poll() is None:
                    self._kill_process_group(proc)
                    try:
                        proc.wait(timeout=5)
                    except Exception:
                        pass
                raise

            err_tmp.seek(0)
            stderr_bytes = err_tmp.read()

        if proc.returncode != 0:
            shutil.rmtree(destination_path, ignore_errors=True)
            err_clean = redact_url(stderr_bytes.decode("utf-8", errors="replace").strip(), secret_list)
            raise RuntimeError(
                f"Git clone failed for '{redact_url(validated_url, secret_list)}': {err_clean}"
            )

        total_size_bytes = self._dir_size_bytes(destination_path)
        size_mb = total_size_bytes / (1024 * 1024)
        if total_size_bytes > max_bytes:
            shutil.rmtree(destination_path, ignore_errors=True)
            raise ValueError(f"Repository size ({size_mb:.2f} MB) exceeds maximum limit ({self.max_size_mb} MB).")

        repo = git.Repo(destination_path)
        commit_sha = repo.head.commit.hexsha
        active_branch = clean_branch or (repo.active_branch.name if not repo.head.is_detached else "main")

        return CloneResult(
            repository_path=destination_path,
            commit_sha=commit_sha,
            branch=active_branch,
            remote_url=redact_url(validated_url),
        )

    def cleanup(self, destination_dir: Path) -> None:
        """Remove workspace sandbox directory."""
        dest = Path(destination_dir).resolve()
        if dest.exists():
            shutil.rmtree(dest, ignore_errors=True)
