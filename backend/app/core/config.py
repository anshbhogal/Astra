import base64
import hashlib
import json
from typing import List, Optional, Union
from urllib.parse import urlparse
from cryptography.fernet import Fernet, MultiFernet
from pydantic import Field, field_validator, model_validator
from pydantic_settings import BaseSettings, SettingsConfigDict


_DEV_DEFAULT_SECRETS = {
    "JWT_SECRET": {
        "super_secure_astra_jwt_secret_key_change_in_production_2026",
        "super_secret_jwt_key_here_please_change",
    },
    "GITHUB_WEBHOOK_SECRET": {
        "astra_secure_webhook_key_64chars_dev_environment_2026",
        "astra_webhook_secret_key_2026",
    },
    "SANDBOX_SERVICE_TOKEN": {
        "astra_sandbox_runner_internal_token_2026",
    },
    "MODEL_SIGNING_KEY": {
        "astra-dev-model-signing-key-not-for-production-2026",
    },
    "DATABASE_URL_PASSWORD": {
        "astra_secret_password",
    },
}

_DEV_FALLBACK_FERNET_KEY = base64.urlsafe_b64encode(
    hashlib.sha256(b"astra-dev-webhook-fernet-key-2026").digest()
).decode("ascii")
_DEV_FALLBACK_NOTIFICATION_FERNET_KEY = base64.urlsafe_b64encode(
    hashlib.sha256(b"astra-dev-notification-fernet-key-2026").digest()
).decode("ascii")
_DEV_FALLBACK_REPO_TOKEN_FERNET_KEY = base64.urlsafe_b64encode(
    hashlib.sha256(b"astra-dev-repo-token-fernet-key-2026").digest()
).decode("ascii")
_DEV_FALLBACK_MODEL_SIGNING_KEY = "astra-dev-model-signing-key-not-for-production-2026"
_DEV_DEFAULT_REDIS_PASSWORDS = {"astra_dev_redis_password"}


def _parse_fernet_keys(val: Optional[str]) -> List[bytes]:
    if not val or not val.strip():
        return []
    keys: List[bytes] = []
    for raw in val.split(","):
        part = raw.strip()
        if not part:
            continue
        try:
            Fernet(part.encode("ascii"))
            keys.append(part.encode("ascii"))
        except Exception:
            return []
    return keys


def _is_valid_fernet_key(val: Optional[str]) -> bool:
    return bool(_parse_fernet_keys(val))


def _is_unsafe_secret(val: Optional[str], defaults: set[str]) -> bool:
    if not val or not val.strip():
        return True
    low = val.strip().lower()
    if low in defaults:
        return True
    return "change_in_production" in low or "dev_environment" in low


class Settings(BaseSettings):
    PROJECT_NAME: str = "ASTRA"
    VERSION: str = "1.0.0"
    ENVIRONMENT: str = "development"
    LOG_LEVEL: str = "INFO"
    API_V1_STR: str = "/api/v1"

    # Database (Docker container service: postgres)
    DATABASE_URL: str = Field(
        default="postgresql+asyncpg://astra_user:astra_secret_password@postgres:5432/astra_db"
    )

    # Redis & Celery (Docker container service: redis)
    REDIS_URL: str = Field(default="redis://redis:6379/0")
    CELERY_BROKER_URL: str = Field(default="redis://redis:6379/0")
    CELERY_RESULT_BACKEND: str = Field(default="redis://redis:6379/1")

    # Security & JWT
    JWT_SECRET: str = Field(
        default="super_secure_astra_jwt_secret_key_change_in_production_2026"
    )
    JWT_ALGORITHM: str = "HS256"
    ACCESS_TOKEN_EXPIRE_MINUTES: int = 15  # Strict 15-minute access token TTL
    REFRESH_TOKEN_EXPIRE_DAYS: int = 7     # 7-day refresh token TTL
    REFRESH_TOKEN_COOKIE_NAME: str = "astra_refresh_token"

    @field_validator("JWT_SECRET")
    def validate_jwt_secret(cls, v: str) -> str:
        if not v or len(v.strip()) < 32:
            raise ValueError(
                "JWT_SECRET must be at least 32 characters in length for cryptographic security."
            )
        insecure_keys = {
            "secret",
            "password",
            "changeme",
            "12345678901234567890123456789012",
            "super_secret_jwt_key_here_please_change"
        }
        if v.strip().lower() in insecure_keys:
            raise ValueError("JWT_SECRET cannot use a known insecure default value.")
        return v

    GITHUB_WEBHOOK_SECRET: str = Field(
        default="astra_secure_webhook_key_64chars_dev_environment_2026",
        description="GitHub Webhook HMAC SHA-256 secret key."
    )

    SANDBOX_SERVICE_TOKEN: str = Field(
        default="astra_sandbox_runner_internal_token_2026",
        description="Shared internal authentication token for sandbox_runner."
    )

    WEBHOOK_ENCRYPTION_KEY: Optional[str] = Field(
        default=None,
        description="Comma-separated Fernet keys (MultiFernet) for per-project webhook secrets (required outside dev/test).",
    )
    NOTIFICATION_ENCRYPTION_KEY: Optional[str] = Field(
        default=None,
        description="Comma-separated Fernet keys (MultiFernet) for notification channel targets (required outside dev/test).",
    )
    REPO_TOKEN_ENCRYPTION_KEY: Optional[str] = Field(
        default=None,
        description="Comma-separated Fernet keys (MultiFernet) for stored repository access tokens (required outside dev/test).",
    )
    MODEL_SIGNING_KEY: Optional[str] = Field(
        default=None,
        description="HMAC-SHA256 signing key for ML model sidecars (required outside dev/test).",
    )
    ALLOW_GLOBAL_WEBHOOK_SECRET: Optional[bool] = Field(
        default=None,
        description="Enable legacy global GITHUB_WEBHOOK_SECRET webhook routes (defaults False outside dev/test).",
    )

    @field_validator("ALLOW_GLOBAL_WEBHOOK_SECRET", mode="before")
    def parse_optional_bool(cls, v):
        if v is None or (isinstance(v, str) and not v.strip()):
            return None
        return v

    @property
    def allow_global_webhook_secret(self) -> bool:
        if self.ALLOW_GLOBAL_WEBHOOK_SECRET is not None:
            return bool(self.ALLOW_GLOBAL_WEBHOOK_SECRET)
        return (self.ENVIRONMENT or "development").strip().lower() in {"development", "dev", "test", "local"}

    def get_effective_webhook_fernet(self) -> MultiFernet:
        keys = _parse_fernet_keys(self.WEBHOOK_ENCRYPTION_KEY)
        if keys and keys[0].decode("ascii") != _DEV_FALLBACK_FERNET_KEY:
            return MultiFernet([Fernet(k) for k in keys])
        env = (self.ENVIRONMENT or "development").strip().lower()
        if env in {"development", "dev", "test", "local"}:
            if keys:
                return MultiFernet([Fernet(k) for k in keys])
            return MultiFernet([Fernet(_DEV_FALLBACK_FERNET_KEY.encode("ascii"))])
        raise ValueError("WEBHOOK_ENCRYPTION_KEY must be a valid non-default Fernet key outside development.")

    def get_effective_webhook_encryption_key(self) -> bytes:
        keys = _parse_fernet_keys(self.WEBHOOK_ENCRYPTION_KEY)
        if keys and keys[0].decode("ascii") != _DEV_FALLBACK_FERNET_KEY:
            return keys[0]
        env = (self.ENVIRONMENT or "development").strip().lower()
        if env in {"development", "dev", "test", "local"}:
            if keys:
                return keys[0]
            return _DEV_FALLBACK_FERNET_KEY.encode("ascii")
        raise ValueError("WEBHOOK_ENCRYPTION_KEY must be a valid non-default Fernet key outside development.")

    def get_effective_notification_fernet(self) -> MultiFernet:
        keys = _parse_fernet_keys(self.NOTIFICATION_ENCRYPTION_KEY)
        if keys and keys[0].decode("ascii") != _DEV_FALLBACK_NOTIFICATION_FERNET_KEY:
            return MultiFernet([Fernet(k) for k in keys])
        env = (self.ENVIRONMENT or "development").strip().lower()
        if env in {"development", "dev", "test", "local"}:
            if keys:
                return MultiFernet([Fernet(k) for k in keys])
            return MultiFernet([Fernet(_DEV_FALLBACK_NOTIFICATION_FERNET_KEY.encode("ascii"))])
        raise ValueError("NOTIFICATION_ENCRYPTION_KEY must be a valid non-default Fernet key outside development.")

    def get_effective_repo_token_fernet(self) -> MultiFernet:
        keys = _parse_fernet_keys(self.REPO_TOKEN_ENCRYPTION_KEY)
        if keys and keys[0].decode("ascii") != _DEV_FALLBACK_REPO_TOKEN_FERNET_KEY:
            return MultiFernet([Fernet(k) for k in keys])
        env = (self.ENVIRONMENT or "development").strip().lower()
        if env in {"development", "dev", "test", "local"}:
            if keys:
                return MultiFernet([Fernet(k) for k in keys])
            return MultiFernet([Fernet(_DEV_FALLBACK_REPO_TOKEN_FERNET_KEY.encode("ascii"))])
        raise ValueError("REPO_TOKEN_ENCRYPTION_KEY must be a valid non-default Fernet key outside development.")

    def get_effective_model_signing_key(self) -> bytes:
        if self.MODEL_SIGNING_KEY and not _is_unsafe_secret(
            self.MODEL_SIGNING_KEY, _DEV_DEFAULT_SECRETS["MODEL_SIGNING_KEY"]
        ):
            return self.MODEL_SIGNING_KEY.strip().encode("utf-8")
        env = (self.ENVIRONMENT or "development").strip().lower()
        if env in {"development", "dev", "test", "local"}:
            if self.MODEL_SIGNING_KEY and self.MODEL_SIGNING_KEY.strip():
                return self.MODEL_SIGNING_KEY.strip().encode("utf-8")
            return _DEV_FALLBACK_MODEL_SIGNING_KEY.encode("utf-8")
        raise ValueError("MODEL_SIGNING_KEY must be set to a non-default secret outside development.")

    def _find_default_secrets(self) -> List[str]:
        flagged: List[str] = []
        if _is_unsafe_secret(self.JWT_SECRET, _DEV_DEFAULT_SECRETS["JWT_SECRET"]):
            flagged.append("JWT_SECRET")
        if _is_unsafe_secret(self.GITHUB_WEBHOOK_SECRET, _DEV_DEFAULT_SECRETS["GITHUB_WEBHOOK_SECRET"]):
            flagged.append("GITHUB_WEBHOOK_SECRET")
        if _is_unsafe_secret(self.SANDBOX_SERVICE_TOKEN, _DEV_DEFAULT_SECRETS["SANDBOX_SERVICE_TOKEN"]):
            flagged.append("SANDBOX_SERVICE_TOKEN")
        wh_keys = _parse_fernet_keys(self.WEBHOOK_ENCRYPTION_KEY)
        if not wh_keys or wh_keys[0].decode("ascii") == _DEV_FALLBACK_FERNET_KEY:
            flagged.append("WEBHOOK_ENCRYPTION_KEY")
        if not self.MODEL_SIGNING_KEY or _is_unsafe_secret(
            self.MODEL_SIGNING_KEY, _DEV_DEFAULT_SECRETS["MODEL_SIGNING_KEY"]
        ):
            flagged.append("MODEL_SIGNING_KEY")
        notif_keys = _parse_fernet_keys(self.NOTIFICATION_ENCRYPTION_KEY)
        if not notif_keys or notif_keys[0].decode("ascii") == _DEV_FALLBACK_NOTIFICATION_FERNET_KEY:
            flagged.append("NOTIFICATION_ENCRYPTION_KEY")
        repo_keys = _parse_fernet_keys(self.REPO_TOKEN_ENCRYPTION_KEY)
        if not repo_keys or repo_keys[0].decode("ascii") == _DEV_FALLBACK_REPO_TOKEN_FERNET_KEY:
            flagged.append("REPO_TOKEN_ENCRYPTION_KEY")
        parsed_redis = urlparse(self.REDIS_URL or "")
        if not parsed_redis.password or _is_unsafe_secret(
            parsed_redis.password, _DEV_DEFAULT_REDIS_PASSWORDS
        ):
            flagged.append("REDIS_URL password")
        parsed_db = urlparse(self.DATABASE_URL or "")
        if parsed_db.password is not None and _is_unsafe_secret(
            parsed_db.password, _DEV_DEFAULT_SECRETS["DATABASE_URL_PASSWORD"]
        ):
            flagged.append("DATABASE_URL password")
        return flagged

    def get_startup_security_warnings(self) -> List[str]:
        """Return non-secret startup warnings whenever ENVIRONMENT is unset or default secrets remain."""
        warnings_list: List[str] = []
        if "ENVIRONMENT" not in self.model_fields_set:
            warnings_list.append(
                "SECURITY WARNING: ENVIRONMENT is unset; defaulting to 'development'. Set ENVIRONMENT explicitly."
            )
        default_names = self._find_default_secrets()
        if default_names:
            warnings_list.append(
                "SECURITY WARNING: Development default or placeholder secret(s) in use for: "
                + ", ".join(default_names)
                + ". Override before production use."
            )
        return warnings_list

    @model_validator(mode="after")
    def validate_production_secrets(self) -> "Settings":
        """Refuse to start outside dev/test/local when known dev defaults or placeholders remain."""
        env = (self.ENVIRONMENT or "development").strip().lower()
        if env in {"development", "dev", "test", "local"}:
            return self

        flagged = self._find_default_secrets()
        if flagged:
            raise ValueError(
                f"{flagged[0]} must be overridden with a non-default secret in non-development environments."
            )
        for origin in self.CORS_ORIGINS or []:
            parsed_origin = urlparse(str(origin).strip())
            orig_host = (parsed_origin.hostname or "").lower().rstrip(".")
            if orig_host in {"localhost", "127.0.0.1", "::1", "0.0.0.0"}:
                raise ValueError(
                    f"CORS_ORIGINS cannot contain localhost/loopback origin '{origin}' in non-development environments."
                )
        return self

    @field_validator("GITHUB_WEBHOOK_SECRET")
    def validate_webhook_secret(cls, v: str) -> str:
        if not v or v.strip() == "astra_webhook_secret_key_2026":
            raise ValueError(
                "GITHUB_WEBHOOK_SECRET must be configured and cannot use the insecure default 'astra_webhook_secret_key_2026'."
            )
        return v

    # Reverse Proxy Trust
    TRUSTED_PROXY_IPS: str = Field(
        default="127.0.0.1,172.28.0.10",
        description="Comma-separated trusted proxy peer IPs for Uvicorn --forwarded-allow-ips (never '*').",
    )

    @field_validator("TRUSTED_PROXY_IPS")
    def validate_trusted_proxy_ips(cls, v: str) -> str:
        items = [item.strip() for item in (v or "").split(",") if item.strip()]
        if not items or "*" in items:
            raise ValueError("TRUSTED_PROXY_IPS must be explicit non-wildcard peer IPs (never '*').")
        return ",".join(items)

    # Server-controlled Target Environment Policy for User Test Runs (WS4b)
    TEST_RUN_ENVIRONMENT_TYPE: str = Field(
        default="EXTERNAL",
        description="Server-enforced environment mode for user-triggered API test runs (EXTERNAL only).",
    )
    TEST_RUN_ALLOWED_NETWORKS: List[str] = Field(
        default_factory=list,
        description="Server-controlled SSRF network allowlist for user-triggered test runs.",
    )

    @field_validator("TEST_RUN_ENVIRONMENT_TYPE")
    def validate_test_run_env_type(cls, v: str) -> str:
        val = (v or "").strip().upper()
        if val != "EXTERNAL":
            raise ValueError("TEST_RUN_ENVIRONMENT_TYPE must be 'EXTERNAL' for user-triggered test runs.")
        return val

    # CORS
    CORS_ORIGINS: List[str] = [
        "http://localhost:3000",
        "http://127.0.0.1:3000",
        "http://localhost:5173",
        "http://127.0.0.1:5173"
    ]

    @field_validator("CORS_ORIGINS", mode="before")
    def parse_cors_origins(cls, v: Union[str, List[str]]) -> List[str]:
        if isinstance(v, str):
            if v.startswith("["):
                try:
                    return json.loads(v)
                except Exception:
                    pass
            return [i.strip() for i in v.split(",")]
        return v

    # External LLM Provider (Google Gemini)
    GEMINI_API_KEY: Optional[str] = Field(
        default=None,
        description="Google Gemini API Key (never logged or exposed to client)."
    )
    GEMINI_MODEL: str = Field(
        default="gemini-1.5-flash",
        description="Configured Google Gemini model identifier."
    )

    model_config = SettingsConfigDict(
        env_file=".env", env_file_encoding="utf-8", case_sensitive=True, extra="ignore"
    )


settings = Settings()
