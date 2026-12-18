# ASTRA Upgrade & Operations Notes (WS0–WS7 Hardening Release)

This document summarizes all configuration, database migration, API behavior, and deployment changes introduced across the WS0–WS6 security and precision hardening release.

---

## 1. Required Production Environment Variables

In any non-development environment (`ENVIRONMENT` outside `development`, `dev`, `test`, `local`), the backend (`backend/app/core/config.py`) and `sandbox_runner` (`sandbox_runner/main.py`) fail fast at startup if any of the following variables are missing or remain set to development defaults/placeholders:

| Variable | Purpose | Production Requirement |
|---|---|---|
| `ENVIRONMENT` | Runtime mode (`development`, `test`, `production`) | Set explicitly (`production` disables `/docs`, `/redoc`, `/api/v1/openapi.json` and enables strict secret & CORS validation). |
| `POSTGRES_PASSWORD` / `DATABASE_URL` | PostgreSQL connection credentials | Must not use `astra_secret_password`. |
| `REDIS_PASSWORD` / `REDIS_URL` / `CELERY_BROKER_URL` / `CELERY_RESULT_BACKEND` | Authenticated Redis (`--requirepass`) for rate limits, JWT denylist, webhook limiters, and Celery | Must carry a non-empty password that is not `astra_dev_redis_password`. |
| `JWT_SECRET` | HS256 signing key for access tokens | >= 32 chars, must not use development defaults or placeholder markers. |
| `GITHUB_WEBHOOK_SECRET` | Legacy fallback HMAC key (when enabled) | Must be overridden even when `ALLOW_GLOBAL_WEBHOOK_SECRET=false`. |
| `WEBHOOK_ENCRYPTION_KEY` | Comma-separated Fernet keys (`MultiFernet`, newest first) for per-project webhook secrets | Valid Fernet key(s), distinct from dev fallback. |
| `NOTIFICATION_ENCRYPTION_KEY` | Comma-separated Fernet keys (`MultiFernet`) for Slack/Teams notification webhook URLs | Valid Fernet key(s), distinct from dev fallback. |
| `REPO_TOKEN_ENCRYPTION_KEY` | Comma-separated Fernet keys (`MultiFernet`) for per-project Git HTTPS access tokens | Valid Fernet key(s), distinct from dev fallback. |
| `MODEL_SIGNING_KEY` | HMAC-SHA256 key verifying `.hmac` sidecars before `joblib.load` | Non-default secret; `ml/models` directory should be mounted read-only on `backend`. |
| `SANDBOX_SERVICE_TOKEN` | Bearer token shared between `backend`/`celery_worker` and `sandbox_runner` | Non-default secret enforced by both `Settings` and `sandbox_runner`. |
| `CORS_ORIGINS` | Allowed browser origins & CSRF `Origin` allowlist for `/auth/refresh` and `/auth/logout` | JSON list of origins; cannot contain `localhost`, `127.0.0.1`, `::1`, or `0.0.0.0` outside dev/test/local. |
| `TRUSTED_PROXY_IPS` / `FORWARDED_ALLOW_IPS` | Explicit reverse-proxy peer IPs trusted for `X-Forwarded-For` | Explicit comma-separated IPs (e.g., `127.0.0.1,172.29.0.10`); wildcard `*` is rejected. |
| `ALLOW_GLOBAL_WEBHOOK_SECRET` | Controls legacy global `/webhooks/github` routes | Defaults to `false` outside dev/test/local (`true` only during temporary transition). |
| `ALLOWED_REPO_HOSTS` / `ALLOW_CUSTOM_REPO_HOSTS` | Allowed Git HTTPS hosts for cloning | Defaults to `github.com,gitlab.com,bitbucket.org`; `ALLOW_CUSTOM_REPO_HOSTS=false`. |
| `TEST_RUN_ENVIRONMENT_TYPE` / `TEST_RUN_ALLOWED_NETWORKS` | Server-controlled execution policy | `TEST_RUN_ENVIRONMENT_TYPE` must be `EXTERNAL`; `TEST_RUN_ALLOWED_NETWORKS=[]`. |
| `CELERY_PROCESS_ROLE` | Selects Celery broker retry profile | `client` on `backend`, `worker` on `celery_worker`, `beat` on `celery_beat`. |
| `ASTRA_TLS_CERT_DIR` / `HTTP_HOST_PORT` / `HTTPS_HOST_PORT` | TLS certificate mount (`tls.crt`, `tls.key`) for `docker-compose.prod.yml` | Required when deploying the production Compose stack. |
| `GEMINI_API_KEY` / `GEMINI_MODEL` | Optional external Google Gemini LLM integration | Optional; deterministic analysis, generation, and XGBoost prioritization operate without it. |

See [`.env.example`](../.env.example) for the full variable list including sandbox runtime options (`SANDBOX_RUNNER_URL`, `SANDBOX_SCRATCH_ROOT`, `ASTRA_SCRATCH_DIR`, `ALLOWED_IMAGES`, `APR_SANDBOX_IMAGE`, `UNIT_SANDBOX_IMAGE`, `SANDBOX_MOCK_NETWORK`, `SANDBOX_MOCK_BIND_HOST`, `SANDBOX_MOCK_PORT_MIN`, `SANDBOX_MOCK_PORT_MAX`, `LOCAL_SANDBOX_ALLOWED_HOSTS`, `ASTRA_ALLOW_UNSAFE_LOCAL_EXECUTION`).

---

## 2. Database Migrations (`0019` – `0023`)

Run `alembic upgrade head` before starting application workers:

- **`0019_project_webhook_secrets_and_body_sha256`:** Adds encrypted per-project webhook secrets on `projects` and `body_sha256` replay tracking on `webhook_events`.
- **`0020_defect_test_origin`:** Adds `defect_test_origin` (`GENERATED` / `USER`) on `failure_analyses` and `g2_defects`.
- **`0021_webhook_body_sha256_project_scope`:** Scopes `webhook_events.body_sha256` deduplication uniqueness by `(project_id, body_sha256)`.
- **`0022_test_suite_generated_sha256`:** Persists `test_suites.generated_test_sha256` prior to sandbox execution so developer edits to generated tests automatically flip attribution to `USER`.
- **`0023_fk_indexes_and_repo_token`:** Adds 46 foreign-key/filter indexes across domain and canonical tables plus `projects.repo_access_token_encrypted`.

---

## 3. Webhook URL & Authentication Changes

1. **Project-Scoped Webhooks (Recommended & Default in Production):**
   - CI push/PR webhooks: `POST /api/v1/webhooks/github/{project_id}`
   - APR PR-merge webhooks: `POST /api/v1/repair/webhooks/github/{project_id}/pr-merged`
   - Projects created prior to migration `0019` have `webhook_secret_encrypted = NULL` (`webhook_secret_configured: false` in project API responses). Until rotated by an admin/owner via `POST /api/v1/projects/{project_id}/webhook-secret/rotate`, project-scoped webhook deliveries return `401 Invalid webhook signature.` identically to unknown project IDs.
   - Legacy global routes (`/webhooks/github`, `/repair/webhooks/github/pr-merged`) return `404` outside dev/test/local unless `ALLOW_GLOBAL_WEBHOOK_SECRET=true`.
   - Note for pre-upgrade deployments: rotate webhook secrets on existing projects and update GitHub repository webhook URLs to the project-scoped URLs above.
2. **In-Memory Auth Tokens & CSRF Origin Check:**
   - The frontend no longer stores access tokens in `localStorage`; sessions restore on load via single-flight `POST /api/v1/auth/refresh` (`HttpOnly` cookie, `SameSite=Lax`, `Path=/api/v1/auth`, `Secure` on HTTPS/production).
   - `POST /api/v1/auth/refresh` and `POST /api/v1/auth/logout` validate `Origin` against `CORS_ORIGINS` (`403` on mismatch).
   - Pre-upgrade JWTs minted under an old/rotated `JWT_SECRET` or stale `token_version` fail cleanly with `401 Unauthorized` so clients re-authenticate.
3. **Report Exports & Docs:**
   - `GET /api/v1/analytics/export` no longer accepts `?token=...` query parameters; callers must send `Authorization: Bearer <token>`.
   - `/docs`, `/redoc`, and `/api/v1/openapi.json` are disabled when `ENVIRONMENT != "development"`.

---

## 4. Sandbox, Repository, and Celery Operational Changes

- **Execution Environment Policy:** User-triggered API test runs force `environment_type=EXTERNAL` with SSRF/IP pinning unless `use_sandbox_server=true` is explicitly requested to bind to the project's managed sandbox mock server (`host:port` allowlisted). Requesting caller-supplied `environment_type` or `allowed_networks` returns HTTP `422`.
- **Docker Compose Services:**
  - `docker-compose.prod.yml` terminates TLS on `frontend` (`nginx.prod.conf`), keeps `postgres` and `redis` unexposed to the host, runs `redis --requirepass`, mounts `/app/ml/models:ro` on `backend`, and isolates Docker API access through digest-pinned `docker_socket_proxy` (`IMAGES=0`, `EXEC=0`, `VOLUMES=0`, `NETWORKS=0`).
  - `celery_beat` runs as its own dedicated service (no `-B` flag on `celery_worker`) executing the stuck-job reaper every 30s (`task_time_limit=900s + 60s` grace).
- **MultiFernet Notification & Repo Token Keys:**
  - Legacy `enc_v1:` notification channel targets remain readable and automatically upgrade on write via `reencrypt_notification_channel()` or channel update.
  - To rotate `WEBHOOK_ENCRYPTION_KEY`, `NOTIFICATION_ENCRYPTION_KEY`, or `REPO_TOKEN_ENCRYPTION_KEY`, prepend the new Fernet key (`NEW_KEY,OLD_KEY`), deploy, and re-save/rotate records before retiring `OLD_KEY`.
- **ML Artifact Signing:** Previously un-signed v2 benchmark `.joblib` files are no longer loaded without a matching HMAC-SHA256 `.hmac` sidecar signed by `MODEL_SIGNING_KEY`; without a verified artifact, prioritization falls back cleanly to `HeuristicColdStart`.
