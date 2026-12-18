# ASTRA Fix Phase Log

## WS0 — Baseline, Hygiene, and Scanner Determinism

**Date:** 2026-12-13  
**Commit:** `a9acc7f` (`WS0: baseline hygiene and deterministic file scanning (A3, A8)`)

### 1. Environment & Baseline
- **Docker Compose (`docker compose ps`):** All 6 containers running (`astra_backend` healthy, `astra_celery` Up, `astra_frontend` healthy, `astra_postgres` healthy, `astra_redis` healthy, `astra_sandbox_runner` Up).
- **Round-1 Upgrades Commit State:** Round-1 parsing upgrades (Upgrades 1–6) and initial Round-1 audit probes were already committed on `main` (`d0eeefd`..`c18fc30`).
- **Docker Baseline Run (`tests/ engine/tests/ --ignore=engine/tests/audit --ignore=tests/audit -q --tb=short`):**
  - `322 passed, 3 skipped, 23 warnings in 134.88s (0:02:14)`
  - All 18 backend tests that previously failed locally on Windows passed inside `astra_backend` (Linux).

### 2. Test-First Proof (A3 & A8)
- Added `test_file_scanner_logs_and_records_scan_stats`, `test_file_scanner_symlink_cases`, and `test_file_scanner_and_function_extractor_deterministic_and_log_truncation` in `engine/tests/test_file_scanner.py`.
- Failing-first Docker run (`docker exec -e PYTHONPATH=/app astra_backend python -m pytest engine/tests/test_file_scanner.py -v --tb=short`):
  - Exited 1 with `ImportError: cannot import name 'ScanStats' from 'engine.analyzer.file_scanner'`.

### 3. Implemented Fixes
- **`engine/analyzer/file_scanner.py`:**
  - Added `ScanStats` dataclass (`scanned`, `skipped_size`, `skipped_symlink`, `skipped_ignored_suffix`, `truncated_by_max_files`, `to_dict()`), exposed via `scanner.last_stats` without changing `FileScanner.scan()` return type (`List[SourceFile]`).
  - Added `WARNING` logs (once per skipped file for size or unsafe/broken symlink, and once when truncated at `max_files`).
  - Sorted `dirs` in-place (`dirs[:] = sorted(...)`) and iterated `sorted(files)` for deterministic traversal.
- **`engine/analyzer/function_extractor.py`:**
  - Added named constant `MAX_EXTRACTED_CONTRACTS = 50`.
  - Replaced unstable sort with deterministic total order `(public_first, -purity_estimate, -cyclomatic_complexity, file_path, line_number)`.
  - Logged a `WARNING` including both total count and `MAX_EXTRACTED_CONTRACTS` limit when truncating.
- **`backend/app/tasks/analyzer_tasks.py`:**
  - Attached `scanner.last_stats.to_dict()` into `graph_json.setdefault("stats", {})["scan_stats"]` stored in `ProjectAnalysis.knowledge_graph` without modifying database schema.
- **Ported Round-1 Probes into Permanent Tests (`engine/tests/`):**
  - Added `A3`, `A5`, `A8` to `engine/tests/test_file_scanner.py`.
  - Added `B4` (`test_python_ast_parser_hostile_inputs_never_raise`) to `engine/tests/test_python_ast_parser.py`.
  - Added `C7` (`test_jsts_parsers_resist_hostile_redos_inputs`) and `@pytest.mark.xfail(strict=True)` limitation tests (`C4`, `C6`, `C11`) to `engine/tests/test_polyglot_parsers.py`.
  - Added `@session.get` (`D3`) and `caplog` warning assertion (`D16`) to `engine/tests/test_endpoint_extractor.py`.
  - Added `E5` (`test_knowledge_graph_deterministic_edge_sets`) to `engine/tests/test_knowledge_graph.py`.

### 4. Post-WS0 Verification (Docker `astra_backend`)
- **Targeted WS0 suite (`test_file_scanner.py`, `test_python_ast_parser.py`, `test_polyglot_parsers.py`, `test_endpoint_extractor.py`, `test_knowledge_graph.py`):**
  - `27 passed, 3 xfailed in 1.43s`
- **Full Docker suite (`tests/ engine/tests/ --ignore=engine/tests/audit --ignore=tests/audit -q --tb=short`):**
  - `329 passed, 3 skipped, 3 xfailed, 23 warnings in 127.03s (0:02:07)`

---

## WS1 — Fast Configuration Hardening (F-07, F-10, F-20 CI Secret, Rate Limits)

**Date:** 2026-12-13  
**Commit:** `863bae8` (`WS1: harden config, revocation, rate limits, webhooks, export, CI secret (F-07, F-10, F-20)`)

### 1. Pre-WS1 Verification Notes
- **A3 / A8 parent-commit assertions (`HEAD~1`):** `3 failed in 0.78s` (`AssertionError` on missing `last_stats` / `ScanStats`, missing oversize/max_files `WARNING` logs, and missing contract-truncation `WARNING` log).
- **Existing permanent coverage confirmed:** `A6` (`test_file_scanner_halts_walk_and_excludes_noise_files`), `B2` (`test_python_ast_parser_posonly_kwonly_varargs_nested_and_receivers`), `C8` (`test_js_parser_resyncs_brace_depth_after_regex_literal_and_exempts_callbacks`), `D15` (`test_endpoint_extractor_express_nestjs_and_case_sensitivity`).

### 2. Test-First Proof
- Added `backend/tests/security/test_ws1_config_hardening.py` and new tests in `test_jwt_revocation.py`, `test_rate_limiting.py`, `test_webhook_secret.py`, `test_repair_webhook.py`, `ci/astra-action/test_astra_action.py`, and `sandbox_runner/test_sandbox_startup.py`.
- Failing-first Docker run (`tests/security/test_ws1_config_hardening.py ... test_repair_webhook.py`): `7 failed, 16 passed, 3 warnings in 7.96s`.
- Failing-first CI test (`ci/astra-action/test_astra_action.py`): `2 failed in 0.23s`.
- `astra_sandbox_runner` pre-fix check: `validate_service_token_for_env` absent (`False`).

### 3. Implemented Fixes
- **Production fail-fast (`F-07`):** `backend/app/core/config.py` (`Settings.SANDBOX_SERVICE_TOKEN`, `@model_validator validate_production_secrets`), `backend/app/services/sandbox_server_service.py`, `sandbox_runner/main.py` (`validate_service_token_for_env`), `docker-compose.yml` (`ENVIRONMENT` passed to `sandbox_runner`).
- **500 handler hardening (`F-07`):** `backend/app/main.py` (`unhandled_exception_handler` strips `str(exc)`, emits `request_id`, restricts CORS headers strictly to `settings.CORS_ORIGINS`).
- **Redis-down JWT revocation policy (`F-07`):** `backend/app/core/security.py`, `backend/app/core/rbac.py`, `backend/app/core/permissions.py` — local `_LOCAL_JTI_DENYLIST` records logout JTIs when Redis is down; ordinary reads remain allowed after local denylist check; `/auth/refresh` and admin-only routes fail closed with `503`.
- **Report export `?token=` removal (`F-07`):** `backend/app/api/v1/analytics.py` (`export_quality_report` requires `Authorization: Bearer` via `get_current_user`), `frontend/src/components/ReportExportModal.tsx` and `frontend/src/pages/AnalyticsDashboard.tsx` (removed query-token fallback; blob download via `Authorization` header).
- **Rate limits:** `backend/app/api/v1/auth.py` (`@limiter.limit("5/minute")` on `/register`, `@limiter.limit("30/minute")` on `/refresh`), `backend/app/core/rate_limit.py` (safe handling of malformed `Authorization` headers).
- **Webhook replay (`F-10`):** `backend/app/core/webhook_dedupe.py`, `backend/app/api/v1/webhooks.py`, `backend/app/api/v1/repair.py` — require `X-GitHub-Delivery` (`400` if missing) and dedupe `sha256(raw_body)` in Redis with in-process LRU fallback.
- **CI action secret (`F-20`):** `ci/astra-action/action.yml` and `ci/astra-action/run_astra.py` pass and read `ASTRA_API_KEY` via `env:` while warning on deprecated `--api-key`.

### 4. Post-WS1 Verification
- **Targeted backend security tests (Docker):** `23 passed, 3 warnings in 6.40s`
- **Phase 12 APR API test (Docker):** `1 passed, 2 warnings in 0.96s`
- **CI action tests (local):** `2 passed in 0.08s`
- **`sandbox_runner` startup check (inside rebuilt `astra_sandbox_runner`):** `validate_service_token_for_env('production', 'astra_sandbox_runner_internal_token_2026')` raised `RuntimeError`.
- **Frontend Docker build (`tsc && vite build`):** built cleanly; `astra_frontend` up & healthy.
- **Full Docker suite (`tests/ engine/tests/ --ignore=engine/tests/audit --ignore=tests/audit -q --tb=short`):** `336 passed, 3 skipped, 3 xfailed, 23 warnings in 236.06s (0:03:56)`

---

## WS1b — Review Follow-Up (Commit-After-Success Dedupe, Compose Production Parity, Startup Warnings)

**Date:** 2026-12-13

### 1. Test-First Proof
- Added `test_subprocess_startup_fails_in_production_with_default_secret`, `test_startup_logs_loud_warnings_when_env_unset_or_defaults_used`, `test_webhook_failed_processing_does_not_poison_retry`, `test_repair_webhook_failed_processing_does_not_poison_retry`, and `test_sandbox_runner_startup_warnings`.
- Failing-first Docker output (`tests/security/test_ws1_config_hardening.py tests/security/test_webhook_secret.py tests/security/test_repair_webhook.py`):
  `3 failed, 15 passed, 2 warnings in 8.15s` (`test_startup_logs_loud_warnings_when_env_unset_or_defaults_used`, `test_webhook_failed_processing_does_not_poison_retry`, `test_repair_webhook_failed_processing_does_not_poison_retry`).

### 2. Implemented Changes
- **`docker-compose.yml`:** Changed `backend` and `celery_worker` `ENVIRONMENT` from hardcoded `development` to `${ENVIRONMENT:-development}` and passed `SANDBOX_SERVICE_TOKEN` explicitly to both.
- **Webhook dedupe commit-after-success:** Split `webhook_dedupe.py` (`WEBHOOK_BODY_DEDUPE_TTL_SECONDS = 3600`) into `is_webhook_body_seen` + `record_webhook_body` called only after `await db.commit()` succeeds in `webhooks.py` and `repair.py`, with explicit `await db.rollback()` on commit failure.
- **Loud startup warnings:** Added `Settings._find_default_secrets` / `Settings.get_startup_security_warnings` in `backend/app/core/config.py` invoked in `lifespan` (`backend/app/main.py`), plus `get_sandbox_startup_warnings` in `sandbox_runner/main.py` logging `WARNING`s whenever `ENVIRONMENT` is unset or default/placeholder secrets are active (without exposing secret values).

### 3. Verification
- `docker compose config` with `ENVIRONMENT=production` and non-default secrets confirmed `ENVIRONMENT: production` and `SANDBOX_SERVICE_TOKEN` reach `backend`, `celery_worker`, and `sandbox_runner` (and not `frontend`).
- Negative process-startup tests (`python -c "import app.main"` in `astra_backend` and `python -c "import main"` in `astra_sandbox_runner` with `ENVIRONMENT=production` and default `SANDBOX_SERVICE_TOKEN`) both exited non-zero.
- Recursive repo grep for `(\?|&)token=` confirmed zero remaining producers outside `test_ws1_config_hardening.py`.
- Targeted WS1/WS1b security suite (`astra_backend`): `27 passed, 3 warnings in 10.68s`.
- Full Docker suite (`tests/ engine/tests/ --ignore=engine/tests/audit --ignore=tests/audit -q --tb=short`): `340 passed, 3 skipped, 3 xfailed, 23 warnings in 172.18s (0:02:52)`.

---

## WS1c — Proxy Headers, Webhook Unique-Constraint Race, `.env` Warning Precision, Comment Cleanup

**Date:** 2026-12-13

### 1. Test-First Proof
- Added `test_proxy_headers_trusted_vs_untrusted_peer_rate_limiting`, `test_webhook_delivery_id_integrity_error_returns_duplicate_ignored`, and `test_startup_warning_respects_dotenv_via_model_fields_set`.
- Failing-first Docker output (`test_rate_limiting.py`, `test_webhook_secret.py`, `test_ws1_config_hardening.py`): `3 failed, 11 passed, 2 warnings in 6.14s`.

### 2. Implemented Changes
- **Reverse-proxy client IP trust:** Added `TRUSTED_PROXY_IPS` (`127.0.0.1,172.28.0.10`, validator rejecting `*`) in `backend/app/core/config.py`, enabled `--proxy-headers --forwarded-allow-ips` in `backend/Dockerfile` and `docker-compose.yml`, and pinned `frontend` (`nginx`) to static IP `172.28.0.10` on `astra_net` (`172.28.0.0/24`).
- **Webhook TTL & concurrent `delivery_id` race:** Set `WEBHOOK_BODY_DEDUPE_TTL_SECONDS = 86400` in `backend/app/core/webhook_dedupe.py` and caught unique-constraint `IntegrityError` (`uq_provider_delivery_id` / `pgcode == "23505"`) in `backend/app/api/v1/webhooks.py` to return `DUPLICATE_IGNORED` (`202`) instead of `500`.
- **`.env`-aware `ENVIRONMENT` warning:** Changed `Settings.get_startup_security_warnings` to check `"ENVIRONMENT" not in self.model_fields_set` so `.env` definitions satisfy the check.
- **Comment cleanup:** Fixed duplicate `# 4.` in `webhooks.py` and duplicate `# 2.` in `repair.py`.

---

## WS2 — Authorization Sweep, Child Loaders, Effective Role & Scoping (`F-01`, `F-14`, `F-15`)

**Date:** 2026-12-13  

### 1. Test-First Proof
- Created permanent generated cross-tenant & role matrix suite `backend/tests/security/test_route_auth_matrix.py` covering all 104 HTTP routes (0 WebSocket routes) and `get_project_or_403` `effective_role` behavior.
- Pre-fix Docker run (`tests/security/test_route_auth_matrix.py`): `4 failed, 1 passed, 2 warnings in 14.32s` (`test_get_project_or_403_effective_role_matrix`, `test_cross_tenant_matrix_blocks_every_path_param_route`, `test_project_viewer_blocked_from_all_mutating_routes`, `test_task_status_and_analytics_overview_scoped_by_tenant`).

### 2. Implemented Changes
- **`backend/app/core/permissions.py`:**
  - Rewrote `_authorize_project_access` / `get_project_or_403` so `effective_role = membership.role if membership is not None else current_user.role`, owner fallback applies only to `project.owner_id`, role checks evaluate strictly against `effective_role`, and `min_role=UserRole.ADMIN` preserves Redis-down `503`.
  - Added `get_owned_or_404`, `require_project_access`, `require_owned_resource`, `record_task_owner`, `verify_task_access`, `record_benchmark_run_owner`, and `verify_benchmark_run_access`.
- **Child-ID & Project-ID Route Sweeps (`backend/app/api/v1/`):**
  - Enforced `require_project_access` / `require_owned_resource` (`Depends(...)`, evaluated before body/query validation) and `get_owned_or_404` (`404` on missing/cross-tenant/project-mismatched child IDs) across `projects.py`, `analyzer.py`, `execution.py`, `generator.py`, `intelligence.py`, `failure_analysis.py`, `ml.py`, `regression.py`, `cicd.py`, `analytics.py`, `repair.py`, `code_editor.py`, `tasks.py`, `benchmarks.py`, and `webhooks.py` + services (`analytics_service.py`, `analyzer_service.py`, `execution_service.py`, `ml/healing/versioning.py`).
- **WS1c/Test-Harness Stabilization Caught During Full-Suite Verification:**
  - `sandbox_runner/main.py`: auto-detected container's active Docker network via `_resolve_mock_network()` (fixing `astra_default` vs `astra_net` mismatch introduced in WS1c compose network rename).
  - `backend/app/core/security.py`: `is_redis_available()` resets stale `_redis_client` and retries once before returning `False` across event-loop boundaries.
  - `backend/tests/conftest.py` & `backend/tests/security/test_rate_limiting.py`: configured `NullPool` on test-mode `app.db.session.engine` and overrode `get_db` in `test_proxy_headers_trusted_vs_untrusted_peer_rate_limiting` to eliminate cross-loop `asyncpg` pool `RuntimeError`s.
  - `backend/tests/security/test_repair_auth.py` & `test_tenant_isolation.py`: updated child-ID assertions for `404` non-existence/cross-tenant semantics and seeded real `G2RepairJob`/`G2RepairCandidate` for project-`VIEWER` `403` checks.

### 3. Verification (Docker `astra_backend`)
- **Targeted WS2 18-file suite (`tests/security/test_route_auth_matrix.py` ... `tests/test_existing_features.py`):** `141 passed, 23 warnings in 140.54s (0:02:20)`
- **Full Docker suite (`tests/ engine/tests/ --ignore=engine/tests/audit --ignore=tests/audit -q --tb=short`):** `357 passed, 3 skipped, 3 xfailed, 22 warnings in 243.83s (0:04:03)`
- **Round-2 Backend Audit PoCs (`tests/audit/test_r2_security_backend.py`):** All WS1/WS2 items passed (`test_1_5_cross_tenant_child_idor_all_methods`, `test_1_5_viewer_mutations_on_assigned_project`, `test_1_5_jwt_and_redis_revocation_edge_cases` PASSED; remaining 3 failures are WS1 behavior assertions expecting pre-fix vuln behavior + WS3 `.git` path check).

---

## WS2b — Benchmark Policy, Task TTL/Fallback, Project-Role Single Authority, Notifications & Audit Evidence

**Date:** 2026-12-13  

### 1. Test-First Proof
- Added 6 permanent tests in `backend/tests/security/test_route_auth_matrix.py`: `test_meta_unauthenticated_dummy_route_causes_matrix_failure`, `test_benchmarks_platform_data_access_policy`, `test_task_status_redis_down_fallback_and_ttl_aligned`, `test_project_developer_elevated_from_global_viewer_allowed_on_project_mutations`, `test_redis_dead_host_admin_returns_503_quickly`, `test_notification_channels_mask_target_url_for_non_admin`.
- Failing-first Docker run (`tests/security/test_route_auth_matrix.py`): `4 failed, 7 passed, 2 warnings in 17.51s`.

### 2. Implemented Changes
- **Benchmarks (`permissions.py`, `benchmarks.py`):** Confirmed zero project/tenant references in `BenchmarkRunModel`/`BenchmarkBugResultModel`; removed `record_benchmark_run_owner`, `verify_benchmark_run_access`, `_BENCHMARK_OWNERS_FALLBACK`, and the 20-candidate trace loop. `POST /benchmarks/run` & `/runs` remain `require_roles([ADMIN, DEVELOPER, TESTER])`; read routes remain open to any authenticated user (`get_current_user`).
- **Tasks (`permissions.py`):** Audited all 8 `.delay()` sites (`analyzer_service.py`, `execution_service.py`, `failure_analysis.py`, `generator.py`, `ml.py`, `regression.py`, `tasks.py`, `webhooks.py`; zero `.apply_async()` calls); aligned `_OWNER_TTL_SECONDS = int(celery_app.conf.result_expires or 3600)` (`3600`).
- **Decision 1 (`analyzer.py`, `execution.py`, `generator.py`):** Dropped redundant global `require_roles(...)` from project-scoped routes so `require_project_access`/`require_owned_resource` is the single project-level authority; retained `require_roles` on non-project routes (`create_project`, `benchmarks/run(s)`, `tasks/test`, `admin/*`, and global-admin `/members`).
- **Notifications (`cicd.py`, `cicd_service.py`):** `GET /projects/{project_id}/notifications` never returns raw `target_url`; masks `masked_target` as `"*****"` for non-ADMIN project callers and scheme-masks non-Slack/Teams URLs (`f"{scheme}://*****"`) for ADMIN callers.

### 3. Verification (Docker `astra_backend`)
- **Matrix suite (`tests/security/test_route_auth_matrix.py`):** `11 passed, 2 warnings in 15.34s`
- **Full Docker suite (`tests/ engine/tests/ --ignore=engine/tests/audit --ignore=tests/audit -q --tb=short`):** `363 passed, 3 skipped, 3 xfailed, 22 warnings in 213.53s (0:03:33)`

---

## Future Follow-Ups (WS6)
- Persist `body_sha256` on `WebhookEventModel` (schema migration + DB-backed body-hash dedupe durability across process/Redis restarts).


---

## WS3a — Host-Fallback Removal, APR Hardening & Fixed Mock Template

**Commits:** `e0a9804` (3.1), `d6c2b97` (3.2), `64e583b` (3.3)

### 1. Pre-Checks
- **Nginx `X-Forwarded-For` (`frontend/nginx.conf` line 49):** Changed `$proxy_add_x_forwarded_for` to `$remote_addr`. Live probe against port 3000 (`POST http://127.0.0.1:3000/api/v1/auth/login` with rotating forged `X-Forwarded-For` `198.51.100.1..6`) returned 401 for requests 1-5 and `429` on request 6, confirming clients cannot choose rate-limit buckets.
- **Test DB write audit (`settings.DATABASE_URL`):** `backend/tests/test_rbac_admin_flow.py` (`test_admin_governance_and_rbac_flow`) writes directly to dev Postgres via `async_session_factory()`, `backend/tests/test_code_editor.py` (`test_code_studio_editor_flow`) queries dev Postgres via `ASGITransport(app=app)`, and `backend/tests/test_failure_analysis_api.py` sends unauthenticated/health requests without writes; all other backend DB tests use `client`/`db_session` SQLite fixtures.

### 2. Sub-Step Summary & Full-Suite Counts
- **3.1 (`e0a9804`):** `SandboxClient.execute()` disables local host fallback by default (requires `ASTRA_ALLOW_UNSAFE_LOCAL_EXECUTION=1` AND `ENVIRONMENT in {"development","dev","test","local"}`, logs loud `WARNING`, scrubs env to `PATH`/`LANG`/`PYTHONPATH`). Full Docker suite: `366 passed, 3 skipped, 3 xfailed, 22 warnings in 143.05s`.
- **3.2 (`d6c2b97`):** `SandboxExecutor` removes all `create_subprocess_shell` calls, uses `create_subprocess_exec` with scrubbed env (`PATH`/`LANG`/`PYTHONPATH`), POSIX `setrlimit`, and process-group timeout kills; `PatchValidator` adds path-component anti-tampering at any depth, single-file exact-match check, and added-line AST deny-list + small import allowlist; `ZeroObservedRegressionGate` verifies `git diff --name-only == [target_file]`, restores base tests/config, enforces base-fail/patched-pass JUnit XML parsed from a sandbox-controlled external temp path, and SHA-256 hash-checks `conftest.py`; `repair.py` removes synthetic repo & `sys.exit(0)` stubs. Full Docker suite: `404 passed, 3 skipped, 3 xfailed, 22 warnings in 165.76s`.
- **3.3 (`64e583b`):** Added fixed `/app/mock_template.py` (`sandbox_runner/mock_template.py`) configured via `ASTRA_MOCK_CONFIG` JSON env; `MockServerStartRequest` uses `extra="forbid"` (`server_code` rejected with `422`) and strict `project_name`/`project_id` validation; removed `_generate_mock_server_code` from `SandboxServerService`; rebuilt `astra_sandbox_runner`. Full Docker suite: `407 passed, 3 skipped, 3 xfailed, 22 warnings in 171.17s`.

---

## WS3a2 — Runner Outage Errors, Extended AST Validator, Bounded Mock Inputs, & Test DB Guard

**Date:** 2026-12-14  
**Commit:** `7c9c521` (`WS3a2: SandboxUnavailableError callers, extended AST validator, bounded mock inputs, and test DB guard`)

### 1. Pre-Checks
- **Direct XFF against `localhost:8000` (`POST http://127.0.0.1:8000/api/v1/auth/login` with rotating forged `X-Forwarded-For: 198.51.100.1..6`):** Requests 1–5 returned `401 Unauthorized`, Request 6 returned `429 Too Many Requests`; cleaned only the single rate-limit key `LIMITS:LIMITER/172.28.0.1//api/v1/auth/login/5/1/minute` via `redis-cli DEL` (no `FLUSHDB`).
- **Real project git workspace + APR E2E gap & verification:** `POST /projects/{id}/analyze` clones to `/app/workspaces/{analysis_id}/repository` and deletes the clone in `finally:`; `GET /projects/{id}/code/tree`, `/functions`, and `POST /unit-tests/run` provision a git-backed scratch repo under `/app/scratch/{project.id}`. Verified end-to-end inside `astra_backend` (`test_real_flow_benchmark_git_workspace_and_apr_verified_candidate`) triggering `POST /api/v1/repair/defects/{defect_id}/trigger` against a benchmark module (`orders.py`) through to `COMPLETED` / `VERIFIED` candidate persistence.

### 2. Implemented Changes & Verification
- **`SandboxUnavailableError` propagation:** `SandboxClient.execute()` raises `SandboxUnavailableError` on unreachable runner or `>= 500` responses; updated `UnitTestExecutor`, `analyzer_service.run_project_unit_tests` (persists `TestRun` with `status=TestRunStatus.FAILED` and raises `HTTP 503` with zero `TestResult`/`FailureAnalysisModel`/`DefectClusterModel` rows), and `code_editor.run_developer_tests` (`status="FAILED"`). Verified by `test_unit_test_outage_marks_run_failed_without_defects_or_clusters` (`15 passed` in `test_phase12_apr_api.py`).
- **Extended `PatchValidator` AST deny-list:** Added `DENIED_ADDED_NAMES` (`subprocess`, `shutil`, `socket`, `ctypes`, `importlib`, `pickle`, `getattr`, `setattr`, `delattr`, `globals`, `locals`, `vars`), `DENIED_OS_ATTRS` (`remove`, `unlink`, `rmdir`, `removedirs`, `rename`, `replace`, `chmod`, `chown`, `kill`, `exec*`, `spawn*`), write/append/dynamic `open()` checks, and `__dunder__` attribute rejection; split `TOP_LEVEL_FORBIDDEN_DIRS` (`benchmark`, `benchmarks`) so legitimate package paths like `app/benchmark/` remain allowed (`test_legitimate_fix_in_app_benchmark_package_allowed`).
- **Bounded `MockEndpointSpec` & `MockServerStartRequest` (`sandbox_runner/main.py` & `sandbox_server_service.py`):** Capped `endpoints` at `200`, typed allowed methods/paths/function names, and enforced `_MAX_MOCK_CONFIG_BYTES = 65536` (`HTTP 422` on 2,000 endpoints and 200 KB payloads).
- **Test DB isolation (`backend/tests/conftest.py`):** Switched `test_rbac_admin_flow.py`, `test_code_editor.py`, and `test_failure_analysis_api.py` to SQLite `client`/`db_session` fixtures and added a conftest guard blocking direct `AsyncSessionLocal` / `async_session_factory` against non-test databases (`test_conftest_blocks_direct_dev_database_session` PASSED). Also added `.execution_options(populate_existing=True)` in `permissions._authorize_project_access`.
- **Full Docker suite (`tests/ engine/tests/ --ignore=engine/tests/audit --ignore=tests/audit -q --tb=short`):** `440 passed, 3 skipped, 3 xfailed, 22 warnings in 308.57s`.

---

## WS3b — Socket Proxy, Scratch-Jailed Runner, Isolated Mock Network & Runner-Backed APR

**Date:** 2026-12-14  
**Commit:** `554fb9d` (`WS3b: harden sandbox runner, socket proxy, mock network, and runner-backed APR`)

### 1. Implemented Changes
- **Docker Socket Proxy (`docker-compose.yml`):** Removed direct `/var/run/docker.sock` mount from `sandbox_runner`; added `docker_socket_proxy` (`tecnativa/docker-socket-proxy:latest`) on internal `astra_docker_proxy_net` (`EXEC=0, VOLUMES=0, NETWORKS=0, SECRETS=0, SYSTEM=0, BUILD=0`) with `DOCKER_HOST=tcp://docker_socket_proxy:2375` and `sandbox_runner` healthcheck. All 7 Compose services running (`postgres`, `redis`, `backend`, `frontend`, `docker_socket_proxy`, `sandbox_runner` healthy; `celery_worker` Up).
- **Hardened `sandbox_runner` (`sandbox_runner/main.py`, `sandbox_runner/Dockerfile`):** Installed `pytest==8.3.5`; added `ALLOWED_IMAGES` allowlist (`python:3.11-slim,astra-sandbox_runner:latest`, `400` without `images.pull`); added `_resolve_scratch_subpath` + `_get_host_scratch_root` enforcing strict `/app/scratch` jailing without `..` or symlinks; forced `entrypoint=[]`, `network_mode="none"`, `ulimits` (`nofile`, `nproc`, `fsize`), `noexec,nosuid` on `/tmp` and `/workspace_work`, `astra.service=sandbox_exec` labels, `GET /execute/containers`, and FastAPI `lifespan` orphan container sweep.
- **Dedicated Mock Network & Loopback Binding (`docker-compose.yml`, `sandbox_runner/main.py`):** Configured `SANDBOX_MOCK_NETWORK=astra_sandbox_net` (with no permanent Compose services attached; `sandbox_net_init` exits after creation) and `SANDBOX_MOCK_BIND_HOST=127.0.0.1` reachable via `host.docker.internal` (`extra_hosts: host.docker.internal:host-gateway` on `backend`, `celery_worker`, `sandbox_runner`). Empirically tested `--internal` on `astra_sandbox_net` and observed `ConnectError: [Errno 101] Network is unreachable` for `-p 127.0.0.1` traffic; non-internal bridge blocks DNS to all internal services (`gaierror`) and blocks `sandbox_runner:8001` & `docker_socket_proxy:2375` IPs (`TimeoutError`), while direct RFC1918 IP routing to `172.28.0.2..4` and external egress (`1.1.1.1:53`) remain reachable on Docker Desktop WSL2.
- **Runner-Backed APR Verification (`engine/repair/sandbox_executor.py`, `engine/repair/regression_gate.py`, `engine/execution/sandbox_client.py`):** APR worktrees created under `/app/scratch/apr/<job_id>/worktree`, base test/config files snapshotted into `base_tests/` and mounted read-only via `ro_overlays`, `junit_out/` mounted RW at `/junit_out` outside `/workspace`, `run_test_command` dispatched via `SandboxClient.execute` by default (`ASTRA_ALLOW_UNSAFE_LOCAL_EXECUTION=1` gated behind dev/test only), and `ZeroObservedRegressionGate` reads JUnit XML from `/junit_out` and propagates `SandboxUnavailableError`.

### 2. Verification
- **Targeted Security & APR Suite (`astra_backend`):** `tests/security/test_sandbox_runtime.py` (11 live runtime checks including APR runner RO overlay/JUnit out and mock loopback bind), `test_containerized_sandbox_lifecycle.py`, `test_sandbox_isolation.py`, `engine/tests/test_automated_program_repair.py`: `118 passed, 3 skipped, 2 warnings in 74.76s` (the 3 skipped are existing `test_sandbox_isolation.py` unit checks requiring `docker` Python SDK inside `astra_backend`).
- **Full Docker Suite (`tests/ engine/tests/ --ignore=engine/tests/audit --ignore=tests/audit -q --tb=short`):** `451 passed, 3 skipped, 3 xfailed, 20 warnings in 336.00s (0:05:36)`.

---

## WS3c — Pinned Host Git, Post-Command Integrity, Extended AST, Strict Errors & Proxy Narrowing

**Date:** 2026-12-14  
**Commits:** `7baa311`..`487b939` (`WS3c: finalize sandbox_runner test_sandbox_startup verification` on `main`)

### 1. Implemented Changes
- **(1) Pinned Host Git (`engine/repair/sandbox_executor.py`, `backend/app/api/v1/repair.py`):** Every worktree git invocation resolves `trusted_worktree_gitdir` strictly inside `<repo>/.git/worktrees` before executing untrusted tests and invokes `git -c core.fsmonitor=false -c core.hooksPath=/dev/null -c protocol.ext.allow=never --git-dir=<trusted> --work-tree=<wt>` with clean env (`GIT_CONFIG_NOSYSTEM=1`, `GIT_CONFIG_GLOBAL=/dev/null`).
- **(2) Post-Command Worktree & Conftest Integrity (`engine/repair/regression_gate.py`, `engine/repair/sandbox_executor.py`):** Re-runs `get_changed_files()` after base, patched, and each regression run (`== []` on base, `== [target_file]` after patching); fails loudly when protected test/config files exceed `MAX_RO_OVERLAYS = 64`; skips symlinks/FIFOs (`is_file()`) and caps `conftest.py` size (`1 MiB`) in `_hash_conftest_files`.
- **(3) Defense-in-Depth AST (`engine/repair/patch_validator.py`):** Blocks `.write_text`/`.write_bytes`/`.write`/`.writelines`/`.touch`/`.mkdir`/`.symlink_to`, `os.open`/`fdopen`/`mkfifo`/`link`/`symlink`/`makedirs`/`truncate`, `io`/`atexit`/`threading`, `sys.argv`/`stdout`/`stderr`, and string literals containing `/junit_out`, `/workspace`, `/proc`, `/dev`, or `.xml`. *(Defense in depth; trusted JUnit results channel remains a residual risk.)*
- **(4) `SandboxClient` Errors & Caller Audit (`sandbox_runner/main.py`, `sandbox_client.py`, `code_editor.py`, `analyzer_service.py`, `execution.py`):** Added `infrastructure_error: bool = False` on `SandboxExecutionResponse`/`SandboxResult`; raises `SandboxRequestError` on 4xx and `SandboxUnavailableError` on 5xx/connect/`infrastructure_error`; `code_editor` raises HTTP `503`/`502` instead of returning `"FAILED"`.
- **(5) Defect Node ID Derivation (`backend/app/api/v1/repair.py`):** Derives and validates failing pytest `nodeid` from linked `FailureAnalysisModel`/`TestResult`/`TestCase`/`G2DefectOccurrence`/`G2TestResult`, runs `python -m pytest <nodeid>` as `defect_test_cmd` and `python -m pytest` as `regression_test_cmds`, and fails clearly when no `nodeid` exists.
- **(6) Socket Proxy Digest & Hardening (`docker-compose.yml`, `sandbox_runner/main.py`, `sandbox_runner/test_sandbox_startup.py`):** Pinned `tecnativa/docker-socket-proxy@sha256:411fc62cb99f22a1f50d65d8afee6d8c45de5924fa716d1897bcadb5b8bbe19f`; narrowed `IMAGES=0` (preventing `POST /images/create` pull under `POST=1`, verified live `403` for `exec/start`, `volumes`, `networks`, `images`); gated `/execute/containers` to non-production (`404` in production).
- **(7) Skipped Docker-SDK Cleanup & Mock Network Decision:** Deleted 3 raw Docker-SDK tests in `test_sandbox_isolation.py` superseded by runner-backed `test_sandbox_runtime.py`; renamed `test_runtime_execute_network_none_blocks_internal_services_and_egress`; added strict `xfail` `test_runtime_mock_network_egress_isolation_known_gap`.

### 2. Verification
- **`astra_sandbox_runner` (`pytest /app/test_sandbox_startup.py -v`):** `5 passed, 1 warning in 0.35s` (includes live proxy `403` assertions).
- **Full Docker Suite (`tests/ engine/tests/ --ignore=engine/tests/audit --ignore=tests/audit -q --tb=short`):** `484 passed, 4 xfailed, 22 warnings in 262.57s (0:04:22)` (**0 skipped, 0 failed**).

### 3. Mock-Network Accepted Conditions & Future Follow-Ups
- **Accepted mock-network conditions:** (1) zero user code executes inside mock containers (static `/app/mock_template.py` only); (2) repeat live mock-network isolation & egress probe on a Linux Docker host during **WS7**; (3) allowlist `host.docker.internal` strictly as an **exact-match** SSRF allowlist host in **WS4** (never `startswith`).
- **F-21 (WS4):** Replace global `settings.GITHUB_WEBHOOK_SECRET` with per-project Fernet-encrypted secrets at `/webhooks/github/{project_id}` (and repair webhook) behind `ALLOW_GLOBAL_WEBHOOK_SECRET`, with Alembic migration + `body_sha256` persistence.
- **WS6:** Add a Redis circuit breaker in `get_redis_client`.

## Future Follow-Ups (WS4 & WS6)
- **F-21 (WS4):** Replace global `settings.GITHUB_WEBHOOK_SECRET` with per-project webhook secrets (plus small Alembic migration) to prevent cross-tenant forged webhook delivery.
- **WS6:** Add a Redis circuit breaker in `get_redis_client` alongside persisting `body_sha256` on `WebhookEventModel`.


---

## WS3d — NUL Git Parsing, Whole Test Dir RO Overlays, Worktree Caps & Unit-to-APR End-to-End Pipeline

**Date:** 2026-12-14  
**Commit:** `ef308a0` (`WS3d: NUL git diff, whole test dir RO mounts, worktree limits/reaper, and unit-test-to-APR pipeline`)

### 1. Test-First Proof
- Added `TestWS3dHardenings` (21 items in `engine/tests/test_automated_program_repair.py`) and `test_real_unit_test_run_creates_defect_with_nodeid_and_repairs_to_verified` (`backend/tests/test_phase12_apr_api.py`).
- Failing-first Docker output (`487b939`): `12 failed, 10 passed, 116 deselected, 2 warnings in 20.30s`.

### 2. Implemented Changes
- **(1) Strict `get_changed_files` & `-z` NUL output (`engine/repair/sandbox_executor.py`):** Switched `git diff --name-only -z`, `git ls-files --others --exclude-standard -z`, and `git ls-tree -r -z --name-only HEAD` to `_parse_nul_paths`, removing `__pycache__` and `.pytest_cache` substring exclusions.
- **(2) Real Unit-Test-to-APR Pipeline (`unit_test_executor.py`, `unit_test_synthesizer.py`, `mock_synthesizer.py`, `sandbox_client.py`, `python_parser.py`, `analyzer_service.py`, `analysis_service.py`, `repair.py`, `RootCauseInspectorModal.tsx`):** `UnitTestExecutor.execute_for_repo` executes pytest in `sandbox_runner` with stdlib `--junitxml=/junit_out/unit_report.xml`, parses real `nodeid`s and pytest short/JUnit stack frames in `PythonStackTraceParser`, commits generated unit tests inside `/app/scratch/{project_id}`, flushes `FailureAnalysisModel` before mirroring `G2Defect`, and triggers APR to `COMPLETED`/`VERIFIED`.
- **(3) Whole Test Directory RO Mounts & Size Cap (`engine/repair/sandbox_executor.py`):** `_snapshot_base_tests_and_configs` snapshots whole top-level test dirs (`test`, `tests`, `spec`, `specs`, `fixture`, `fixtures`, `benchmark`, `benchmarks`) plus individual config files up to `DEFAULT_MAX_BASE_TESTS_BYTES = 50 MiB`, rejecting symlinks recursively in `sandbox_runner`.
- **(4) Worktree Limits & Uid-10001 Reaper (`engine/repair/sandbox_executor.py`, `engine/repair/regression_gate.py`, `sandbox_runner/main.py`):** Added post-command `check_worktree_limits()` (`DEFAULT_MAX_WORKTREE_BYTES = 100 MiB`, `DEFAULT_MAX_WORKTREE_FILES = 5000`), `POST /execute/scratch/{job_id}/cleanup`, and `_reap_stale_apr_scratch(max_age_seconds=1800)`.
- **(5) Component-Boundary Literal Matching (`engine/repair/patch_validator.py`):** Replaced naive substring matching with `DENIED_SENSITIVE_PATH_RE = re.compile(r"^/(?:junit_out|workspace|proc|dev)(?:/|$)")` and `lowered.endswith(".xml")`. *(Known limit: broad added-line attribute/name denials such as `open(` write modes and dunder attributes still apply across non-test code.)*
- **(6) Oversize `conftest.py` Anti-Tampering (`engine/repair/regression_gate.py`):** Caught `ValueError` from `_hash_conftest_files` to return `_fail_report(..., tampering=True)`.
- **(7) Pre-Restore Symlink Component Check (`engine/repair/sandbox_executor.py`):** `restore_base_test_and_config_files()` inspects every path component in `protected` for `.is_symlink()` before invoking `git checkout HEAD --`.

### 3. Verification
- Targeted 22 WS3d tests (`astra_backend`): `22 passed, 116 deselected, 2 warnings in 37.60s`.
- Hostile scratch verification (`ls -la /app/scratch/apr && du -sb /app/scratch/apr`): `total 0`, `0 /app/scratch/apr`.
- `astra_sandbox_runner` (`pytest /app/test_sandbox_startup.py -v`): `6 passed, 1 warning in 0.49s`.
- Full Docker suite (`tests/ engine/tests/ --ignore=engine/tests/audit --ignore=tests/audit -q --tb=short`): `506 passed, 4 xfailed, 22 warnings in 342.67s (0:05:42)`.

---

## WS4 — Input Trust Boundaries (`F-06`, `F-08`, `F-09`, `F-11`, `F-21`)

**Date:** 2026-12-14  
**Commit:** `483360b` (`WS4: SSRF/DNS-pinning, repo URL & cloner hardening, Code Studio safety, prompt hygiene, and F-21 per-project webhook secrets (F-06, F-08, F-09, F-11, F-21)`)

### 1. Test-First Proof
- Added `engine/tests/test_ws4_input_boundaries.py` and `backend/tests/security/test_ws4_boundaries_and_webhooks.py`.
- Failing-first Docker output (`ef308a0`): `41 failed, 19 passed, 2 warnings in 16.93s`.

### 2. Implemented Changes
- **SSRF & DNS Rebinding (`F-06`, `engine/security/ssrf_protector.py`, `engine/executor/httpx_runner.py`, `engine/executor/health_checker.py`):** Exact host allowlist matching (no `startswith`; includes exact `host.docker.internal` + `LOCAL_SANDBOX_ALLOWED_HOSTS`), credential rejection, obfuscated IPv4 rejection (`socket.inet_aton`), IPv6 `.ipv4_mapped`/`.sixtofour`/`.teredo` unwrapping, unconditional metadata/link-local block across all modes, and single-lookup IP pinning (`pin_url_to_ip`, `Host` header, `sni_hostname`, `follow_redirects=False`).
- **Repository URL & Cloner Hardening (`F-08`, `engine/analyzer/repo_cloner.py`, `engine/analyzer/path_utils.py`, `engine/analyzer/framework_detector.py`, `engine/analyzer/endpoint_extractor.py`, `backend/app/schemas/project.py`, `backend/app/services/analyzer_service.py`, `backend/app/tasks/analyzer_tasks.py`):** Shared `validate_repository_url` (`https://` + `ALLOWED_REPO_HOSTS` unless `ALLOW_CUSTOM_REPO_HOSTS=1`, no credentials/tokens/local paths/`file://`/`ssh://`/`git://`/`ext::`) enforced across `ProjectCreate`, `ProjectUpdate`, analyze trigger, and `GitRepoCloner`; `redact_url()` scrubbing credentials from exceptions/errors; subprocess watchdog (`timeout_seconds=120`, byte-size polling, `-c protocol.file.allow=never`, `-c protocol.ext.allow=never`, `-c core.hooksPath=/dev/null`, `-c core.symlinks=false`, `GIT_CONFIG_NOSYSTEM=1`); shared `safe_read_text()` used across `FrameworkDetector` and `EndpointExtractor`.
- **Code Studio Hardening (`F-09`, `backend/app/api/v1/code_editor.py`):** Rewrote `safe_resolve` blocking `.git`/`.gitmodules`/`.gitattributes` (case-insensitive), `..`, NUL, backslashes on POSIX, Windows reserved device names, and component-wise `os.path.realpath` symlink escapes; enforced strict branch name regex + `git check-ref-format --branch` and pinned git flags/`--`.
- **LLM Prompt Hygiene (`F-11`, `engine/analysis/redactor.py`, `engine/repair/llm_synthesizer.py`):** Extended `EvidenceRedactor` with Google `AIza*`, GitHub `ghp_`/`github_pat_*`, `sk-*`, Slack `xox*`, AWS `AKIA*`, PEM private keys, `Authorization`, and generic URL/key patterns; redacted all code snippets and failure evidence; wrapped untrusted regions in per-request nonce delimiters `<untrusted_code_{nonce}>` / `<untrusted_failure_evidence_{nonce}>` and neutralized injected tags/backticks.
- **Per-Project Fernet Webhook Secrets & Migration (`F-21`, `backend/app/core/config.py`, `backend/app/core/webhook_crypto.py`, `backend/app/models/domain.py`, `backend/app/db/migrations/versions/0019_project_webhook_secrets_and_body_sha256.py`, `backend/app/schemas/project.py`, `backend/app/services/project_service.py`, `backend/app/api/v1/projects.py`, `backend/app/api/v1/webhooks.py`, `backend/app/api/v1/repair.py`, `backend/requirements.txt`, `docker-compose.yml`):** Added `cryptography>=42.0.0,<45.0.0`, `WEBHOOK_ENCRYPTION_KEY` (required non-default valid Fernet key outside dev/test/local), `ALLOW_GLOBAL_WEBHOOK_SECRET` (defaults False outside dev/test/local), Alembic migration `0019_webhook_secrets_body_sha` (applied to live Postgres), secret generated at project creation and returned once (`ProjectCreateResponse`), admin/owner rotation endpoint `POST /api/v1/projects/{project_id}/webhook-secret/rotate`, project-scoped `POST /api/v1/webhooks/github/{project_id}` and `POST /api/v1/repair/webhooks/github/{project_id}/pr-merged` (verifying per-project HMAC first with identical `401` on unknown project/bad signature, then repository match + tenant PR scoping, plus `WebhookEventModel.body_sha256` DB replay persistence).

### 3. Verification
- Live Postgres Alembic state: `0019_webhook_secrets_body_sha (head)`.
- Compose stack status: all 7 containers healthy/running (`astra_backend`, `astra_celery`, `astra_docker_socket_proxy`, `astra_frontend`, `astra_postgres`, `astra_redis`, `astra_sandbox_runner`).
- Targeted WS4/WS1/Phase3 suite: `60 passed, 2 warnings in 10.67s`; full targeted webhook/APR/editor/matrix runs passed cleanly.
- `astra_sandbox_runner` (`pytest /app/test_sandbox_startup.py -v`): `6 passed, 1 warning in 0.49s`.
- Full Docker suite (`tests/ engine/tests/ --ignore=engine/tests/audit --ignore=tests/audit -q --tb=short`): `566 passed, 4 xfailed, 22 warnings in 309.84s (0:05:09)` (**0 failed, 0 skipped**).
- `/app/scratch/apr`: `total 0`, `0 /app/scratch/apr`.

---

## WS4b — Target-Env Policy, TLS SNI/`verify_ssl`, `ASGITransport` Pinning, Webhook Caps, `code_editor` Safe Git & `defect_test_origin`

**Date:** 2026-12-14  
**Commit:** `0dd3ba7` (`WS4b: target-env policy, TLS SNI/verify_ssl, ASGITransport pinning, webhook caps, code_editor safe git, and defect_test_origin`)

### 1. Test-First Proof
- Added `engine/tests/test_ws4b_security_invariants.py`, `backend/tests/security/test_ws4b_hardening.py`, and cleanup traversal/isolation tests in `sandbox_runner/test_sandbox_startup.py`.
- Failing-first Docker output (`483360b`): `4 failed` in `engine/tests/test_ws4b_security_invariants.py` (`test_verify_ssl_defaults_true_for_external_and_forbids_false`, `test_https_sni_hostname_drives_cert_verification_and_rejects_mismatch`, `test_asgi_transport_bypass_requires_injected_transport_not_url_string`, `test_git_cloner_disables_http_redirects_enforces_https_protocol_and_no_env_local_override`) and `4 failed, 1 passed` in `backend/tests/security/test_ws4b_hardening.py`.

### 2. Implemented Changes
- **(1) Server-Enforced Target Environment (`config.py`, `schemas/execution.py`, `api/v1/execution.py`, `services/execution_service.py`, `tasks/execution_tasks.py`):** Added `TEST_RUN_ENVIRONMENT_TYPE="EXTERNAL"` (validated) and `TEST_RUN_ALLOWED_NETWORKS=[]`; `TestRunCreateRequest` (`extra="forbid"`) rejects caller-supplied `environment_type` or `allowed_networks` with HTTP `422`; `execution_service.trigger_test_run` enforces server `EXTERNAL` + `allowed_networks=[]` + `verify_ssl=True`; `execution_tasks.py` restricts `localhost`->`backend`/`host.docker.internal` rewriting strictly to `LOCAL_SANDBOX`. Updated `backend/tests/test_execution.py` to remove `"environment_type": "LOCAL_SANDBOX"` and `"http://localhost:8000"`.
- **(2) TLS `verify_ssl` & `sni_hostname` (`engine/models/target_env.py`):** `verify_ssl` defaults to `True` for `EXTERNAL` and `False` for `LOCAL_SANDBOX`; `verify_ssl=False` with `EXTERNAL` raises `ValueError`; live local HTTPS test with temp CA + leaf SAN confirms `sni_hostname` mismatch fails and match succeeds via IP pinning.
- **(3) Transport-Based `ASGITransport` Bypass (`engine/executor/httpx_runner.py`):** Keyed `is_in_memory_asgi` exclusively on `isinstance(getattr(custom_client, "_transport", None), httpx.ASGITransport)` with no URL `"testserver"` check; verified real transport `http://testserver` fails DNS.
- **(4) Git Hardening (`engine/analyzer/repo_cloner.py`, `backend/app/api/v1/code_editor.py`):** Added `-c http.followRedirects=false` and confirmed `GIT_ALLOW_PROTOCOL=https` with no settings/env toggle for `allow_local_test_repo` (`http.curloptResolve` tested unsupported in git 2.47.3 -> DNS rebinding during `git clone` remains documented residual risk; private repo support removed pending WS6 per-project encrypted repo token); replaced all `git.Repo`, `repo.git.*`, and `repo.index.commit` calls in `code_editor.py` with `_run_safe_git`.
- **(5) Webhooks & Encryption Key (`webhook_crypto.py`, `webhooks.py`, `repair.py`, `models/domain.py`, `schemas/project.py`):** Project webhook routes accept `project_id: str` and return `401 Invalid webhook signature.` on malformed UUIDs; `read_bounded_webhook_body` enforces 5 MB (`5 * 1024 * 1024`) hard cap (`413`) before HMAC computation; both project webhook routes rate-limited `60/minute` per IP (`get_remote_address`); `ProjectResponse` exposes `webhook_secret_configured: bool`; `WEBHOOK_ENCRYPTION_KEY` dev default verified flagged by startup warning and rejected in production.
- **(6) Runner Scratch Cleanup Tests (`sandbox_runner/test_sandbox_startup.py`):** Verified `POST /execute/scratch/{job_id}/cleanup` rejects `../` and absolute paths, unlinks symlinked job dirs without touching external targets, and leaves sibling job dirs untouched.
- **(7) Persisted `defect_test_origin` (`models/canonical.py`, `models/domain.py`, `services/analysis_service.py`, `schemas/analysis.py`, `api/v1/failure_analysis.py`, `api/v1/code_editor.py`, `api/v1/repair.py`, `0020_defect_test_origin.py`):** Added `defect_test_origin` (`GENERATED` or `USER`) to `failure_analyses` and `g2_defects` via Alembic migration `0020_defect_test_origin` (applied to live Postgres) and exposed on failure-analysis, defect-detail, and editor-defect endpoints.

### 3. Verification
- Live Postgres Alembic state: `0020_defect_test_origin (head)`.
- Targeted WS4 + WS4b Docker tests (`astra_backend`): `21 passed, 9 warnings in 18.20s`.
- `astra_sandbox_runner` rebuilt & tested (`pytest test_sandbox_startup.py -v`): `7 passed, 1 warning in 0.39s`.
- Full Docker suite (`tests/ engine/tests/ --ignore=engine/tests/audit --ignore=tests/audit -q --tb=short`): `575 passed, 4 xfailed, 29 warnings in 328.11s (0:05:28)` (**0 failed, 0 skipped**).
- `/app/scratch/apr`: `total 0`, `0 /app/scratch/apr`. All 7 compose containers healthy/running.


---

## WS4c — Strict Sandbox Port Allowlist, Source-Safe Redactor, Clone Hardening, Global/NAT64 SSRF, Project-Scoped Webhook Dedupe & Worktree Bounds

**Date:** 2026-12-16  
**Commit:** `86856a5` (`WS4c: strict sandbox host:port allowlist, source-safe redactor, clone hardening, is_global SSRF, project-scoped webhook dedupe, and worktree caps`)

### 1. Test-First Proof
- Added `engine/tests/test_ws4c_hardening.py` and `backend/tests/security/test_ws4c_security_and_webhooks.py`, plus extended `sandbox_runner/test_sandbox_startup.py`.
- Failing-first Docker output (`0dd3ba7`): `13 failed, 9 warnings in 7.89s`.

### 2. Implemented Changes
- **(1) Black-Box Mock Server E2E & Exact `host:port` Sandbox Allowlist (`backend/app/schemas/execution.py`, `backend/app/api/v1/execution.py`, `backend/app/services/execution_service.py`, `backend/app/tasks/execution_tasks.py`, `engine/security/ssrf_protector.py`, `backend/tests/test_execution.py`):** Added `use_sandbox_server: bool = False`; rejected `target_base_url` alongside `use_sandbox_server=True` with `422`; built `LOCAL_SANDBOX` config pinned to the live mock server `host:port` with `strict_allowlist_only=True`; enforced exact `host:port` allowlist parsing so `host.docker.internal:5433`/`6379` are rejected; ran real `test_full_execution_engine_flow` E2E against containerized mock server (`E2E_MOCK_SERVER_RESULTS`: `COMPLETED`, `2/2` passed).
- **(2) Source-Safe Redactor Split (`engine/analysis/redactor.py`, `engine/repair/llm_synthesizer.py`):** Split `SOURCE_CODE_PATTERNS` vs `EVIDENCE_GENERIC_PATTERNS`; `LLMSynthesizer.build_prompt` uses `sanitize_code()` on code snippets so `csrf_token = request.form["t"]` stays intact for valid patches while `sanitize_text()` still scrubs evidence.
- **(3) Clone Normalization & Watchdog (`engine/analyzer/repo_cloner.py`):** Added `normalize_clone_url` (`.git` suffix for allowlisted hosts), temporary files instead of `PIPE`, `start_new_session=True` + `os.killpg(..., SIGKILL)`, and ~1s `.git/objects` polling.
- **(4) External Global IP / NAT64 / Multi-IP Retry (`engine/security/ssrf_protector.py`, `engine/executor/health_checker.py`, `engine/executor/httpx_runner.py`):** Enforced `not ip.is_global`, blocked `fec0::/10` and `64:ff9b:1::/48`, unwrapped NAT64 `64:ff9b::/96` embedded IPv4 (`64:ff9b::7f00:1` blocked), and retried across pre-validated `resolved_ips` on `ConnectError`/`ConnectTimeout` without re-resolving DNS.
- **(5) Project-Scoped Webhook Dedupe & Rate Limits (`backend/app/core/webhook_crypto.py`, `webhooks.py`, `repair.py`, `models/domain.py`, `0021_webhook_body_sha256_project_scope.py`, `conftest.py`):** `(IP, project_id)` 600/min rate key, strict 10/min per-IP failed-signature limiter `_enforce_failed_sig_limit`, always compute fallback HMAC (`"unused_dummy_key"`), and project-scoped `body_sha256` dedupe + Alembic migration `0021`.
- **(6) Worktree Dir Counts & Symlink-Safe Cleanup (`engine/repair/sandbox_executor.py`, `sandbox_runner/main.py`):** `check_worktree_limits(max_walk_seconds=5.0)` counts dirs + files and runs before git commands; made `benchmark`/`benchmarks` top-level-only; verified `_rmtree_force_owned` unlinks symlinks without chmodding or deleting target directories.
- **(7) Anti-Spoof `detect_unit_test_origin` (`backend/app/services/analyzer_service.py`, `analysis_service.py`):** Enforces preexisting path, SHA-256 hash match, and git commit author `astra@local` check before classifying a file under `tests/generated/` as `GENERATED`.

### 3. Verification
- Live Postgres Alembic state: `0021_webhook_body_project_idx (head)`.
- `astra_sandbox_runner` (`pytest test_sandbox_startup.py -v`): `8 passed, 1 warning in 0.40s`.
- Full Docker suite BEFORE `86856a5`: `588 passed, 4 xfailed, 36 warnings in 325.88s (0:05:25)` (**0 failed, 0 skipped**).

---

## WS5 — Core Precision: AST Synthesizer, Prefix Resolution, Knowledge Graph v2.0, FaultLocalizer & Real Line Coverage

**Date:** 2026-12-16  
**Commit:** `c5aa177` (`WS5: core precision - AST synthesizer, router prefix resolution, KG v2.0, FaultLocalizer, and real coverage`)

### 1. Test-First Proof
- Added `engine/tests/test_ws5_core_precision.py` (10 items) and `backend/tests/test_ws5_api_precision.py` (1 item).
- Failing-first Docker output (`86856a5`): `9 failed, 1 passed` in `engine/tests/test_ws5_core_precision.py`; BEFORE 16-case type matrix `24 failed, 20 passed` (on generated suite at `parents[3]` depth); BEFORE 10-function operator-flip mutation kill rate: `0/10 (0%)`.

### 2. Implemented Changes
- **A. AST-Driven `UnitTestSynthesizer` (`engine/analyzer/function_extractor.py`, `engine/generator/unit_test_synthesizer.py`, `engine/tests/test_unit_test_synthesizer.py`):** Added `decorators`, `is_method`, `is_staticmethod`, `is_classmethod` to `FunctionContract`; rewrote `UnitTestSynthesizer` with `synthesize_suite_with_report` + `SynthesizeResult`, `ast.parse(ann, mode="eval")` recursive synthesis (`list`, `dict`, `Optional`, `X | None`, `Union`, `Literal`, `tuple`, `bool` before `int`, `datetime`, `date`, `UUID`, `Path`, `Decimal` imports), skip tracking (`skipped_count`, `skipped_reasons`), zero tautological oracles (PEP 484 numeric return oracle `float -> (int, float)` compatibility), class `__init__` instantiation + static/classmethod dispatch, `asyncio.run` default (since `sandbox_runner` lacks `pytest-asyncio`), safe identifiers, and `repr(repo_root)`.
- **B. Endpoint Prefixes, Express Params, TS Returns, Path Templates & Benchmark Recall (`engine/analyzer/models/endpoint.py`, `endpoint_extractor.py`, `parsers/javascript.py`, `parsers/typescript.py`, `executor/httpx_runner.py`):** Balanced `<>`/`()`/`[]`/`{}` return-type scanner in TypeScript; stripped Express context params (`req`, `res`, `next`, `request`, `response`, `ctx`); intra-repo import-graph prefix resolution (`APIRouter`, `include_router`, `Blueprint`, `register_blueprint`, `app.use`) with `confidence=0.6` and `metadata={"prefix_unresolved": True}` for dynamic mounts; `HTTPXTestRunner` substitutes `{x}`, `{x:type}`, `<type:x>`, and `:x` and errors cleanly on unresolved placeholders. Decided `create_benchmark_app()` cross-file factory `/health` inheritance out of scope (`47/51 = 0.922 >= 0.90` overall recall; `47/47 = 1.000 >= 0.98` direct routes).
- **C. Knowledge Graph v2.0 & `FaultLocalizer` (`engine/analyzer/parsers/python_ast.py`, `engine/analyzer/knowledge_graph.py`, `engine/analysis/localization.py`, `backend/app/tasks/analyzer_tasks.py`, `backend/app/schemas/analyzer.py`, `frontend/src/components/KnowledgeGraphVisualizer.tsx`):** Added `graph_schema_version="2.0"`, repo-relative node IDs/`file_path` (including `DiscoveredEndpoint`), 4-tier deterministic `CALLS` resolution + ambiguous-call exclusion & `stats.ambiguous_calls` tracking, component-exact `FaultLocalizer._find_pkg_func_node`, and dual v1/v2 `KnowledgeGraphVisualizer` module mapping.
- **D. Real Line Coverage vs Pass Rate (`sandbox_runner/Dockerfile`, `engine/execution/unit_test_executor.py`, `backend/app/schemas/analyzer.py`, `backend/app/services/analyzer_service.py`, `backend/app/api/v1/code_editor.py`, `backend/tests/security/test_route_auth_matrix.py`, `frontend/src/components/project/types.ts`, `TestSuitesRunsPanel.tsx`):** Installed `coverage==7.6.10` in `sandbox_runner`, separated `pass_rate` from `line_coverage_percent` (`Optional[float] = None` when unavailable — never faking pass rate as coverage), surfaced synthesis skip counts/reasons, and updated UI (`—` when `line_coverage_percent` is `null`).

### 3. Verification
- Rebuilt `astra_sandbox_runner` (`8 passed, 1 warning in 0.37s`) and `astra_frontend` (`tsc && vite build` `✓ 1615 modules transformed. ✓ built in 12.63s`).
- 16-case type matrix AFTER: `generated=35, skipped=4, 35 passed in 0.05s` (0 failures). Mutation kill rate AFTER: `0/10 (0%)` (up from unexecutable/crash errors on collection params before WS5, honestly reflecting that static `isinstance` type oracles do not detect semantic operator flips).
- Benchmark recall (`test_ws5_b_benchmark_apps_recall`): `47/51 = 0.922 >= 0.90` overall (`47/47 = 1.000 >= 0.98` direct).
- Targeted WS5 tests (`engine/tests/test_ws5_core_precision.py`: `10 passed`; `backend/tests/test_ws5_api_precision.py`: `1 passed`; `tests/test_phase12_apr_api.py` + WS5: `19 passed`).
- Full Docker suite BEFORE commit: `599 passed, 4 xfailed, 36 warnings in 399.13s (0:06:39)` (**0 failed, 0 skipped**).


---

## WS5b — Security, Provenance, Multi-Mount Precision & Synthesizer Hardening

**Date:** 2026-12-17  
**Implemented Items:**
1. **Webhook Failed-Signature Limiter (`backend/app/core/webhook_crypto.py`):** Replaced unbounded IP dict with `OrderedDict` LRU buckets bounded to `_FAILED_SIG_BUCKET_MAX_ENTRIES = 10_000`; enforced `20/min` per `(client_ip, project_id)` and `200/min` global per `client_ip`. Failing Project A 30 times leaves Project B unaffected for the same client IP.
2. **DB `generated_test_sha256` Attribution (`backend/app/models/domain.py`, `0022_test_suite_generated_sha256`, `analyzer_service.py`, `unit_test_executor.py`, `code_editor.py`, `schemas/analyzer.py`):** Added nullable `TestSuite.generated_test_sha256`, removed git-author fallback in `detect_unit_test_origin` so `GENERATED` requires matching current file SHA-256 against the DB hash, preserved developer edits to `tests/generated/astra/test_unit_astra.py` on re-run (`USER`), documented Code Studio commits (`current_user.full_name` / `current_user.email`), and surfaced `generation_scope = "contract_smoke"`.
3. **Mock-Server Port Restrictions (`backend/app/services/sandbox_server_service.py`, `backend/app/schemas/execution.py`, `sandbox_runner/main.py`):** Restricted mock-server ports to `SANDBOX_MOCK_PORT_MIN=20000..SANDBOX_MOCK_PORT_MAX=29999` and explicitly rejected compose published ports (`5432, 5433, 6379, 8000, 8001, 3000, 2375`).
4. **Multi-Mount Router Resolution (`engine/analyzer/endpoint_extractor.py`):** Updated `_build_router_resolution` / `_resolve_node` / `_parse_decorator` to resolve all parent mounts and emit one `APIEndpoint` per mount prefix instead of silently taking `parents[0]`. Verified multi-prefix `/v1/items`, `/v2/items` and same-file `create_app()` nested `@custom.get` extraction.
5. **Synthesizer Fuzzing Hardening (`engine/generator/unit_test_synthesizer.py`):** Added `MAX_ANNOTATION_CHARS = 2048`, `MAX_AST_DEPTH = 32`, `MAX_LITERAL_CHOICES = 64`, recursion/memory exception guards in `_parse_annotation_ast`, and `_render_safe_literal` constant-only validation (eliminating `ast.unparse` execution of arbitrary `Literal[__import__('os')...]` nodes). Confirmed `REPO_ROOT = Path('/workspace')` inside container runs and `< 1.0s` execution under adversarial fuzzing.

**Verification:**
- Migration `0022_test_suite_generated_sha256` applied (`alembic upgrade head`).
- `astra_sandbox_runner` rebuilt & verified: `9 passed, 1 warning in 0.38s`.
- Runtime isolation suite: `12 passed, 1 xfailed, 2 warnings in 12.03s`.
- Full Docker suite BEFORE commit: `605 passed, 4 xfailed, 35 warnings in 320.06s (0:05:20)`.


---

## WS6a — Frontend Honesty & Surfacing, In-Memory Auth & CSP, ML Hardening & Provenance, Docs Gating

**Date:** 2026-12-17  
**Implemented Items:**
- **(A) Frontend Honesty & Surfacing:** Updated `backend/app/api/v1/repair.py` (`CandidateResponse` & `list_defect_candidates`) to expose `defect_test_origin`, `defect_test_passed`, `sanity_result`, `regressions_count`, `verified`, `plausible` strictly from `G2RepairVerification`/`G2Defect`; updated `RootCauseInspectorModal.tsx` to render only backend-provided verification fields, show `Not verified` when absent, remove `|| 0.92`, and use origin-aware test wording (`Passes the generated/user test`). Removed hardcoded fallback matrix & hardcoded `detectedBugIds` from `BenchmarkEvaluationPage.tsx` (`BenchmarkMatrixTable.tsx` now displays an explicit empty state + `Simulated` badge). Restored and wired `PriorityHeatmapCard.tsx` in `TestSuitesRunsPanel.tsx` displaying `modelType`, `isTrained`, and `trainingDataNature` from `/projects/{id}/ml/prioritize`. Removed stale `llama3.1` from `LLMConfigDrawer.tsx`. Fixed `ProjectDetail.tsx` endpoint/function catalog unwrapping (`res.data?.items`), passed `graph.stats` + `graph_schema_version` + `prefix_unresolved` through `backend/app/api/v1/analyzer.py`, and surfaced badges for `prefix_unresolved` (`DiscoveredEndpointsTable.tsx`), `ScanStats` + 50-contract cap (`AnalysisStageCard.tsx`, `DiscoveredFunctionsTable.tsx`), `ambiguous_calls`, and JS/TS call-edge notice (`KnowledgeGraphVisualizer.tsx`).
- **(B) In-Memory Auth & Nginx CSP:** Removed all `localStorage` access-token storage from `authStore.ts` and `api.ts`; added startup `/auth/refresh` cookie bootstrap in `App.tsx`/`authStore.ts`; marked refresh cookies `Secure` on HTTPS (`X-Forwarded-Proto: https` or `https` scheme) as well as `production` in `backend/app/api/v1/auth.py`. Moved theme initialization script to `/theme-init.js` (`frontend/public/theme-init.js`), added `Content-Security-Policy` (without `script-src 'unsafe-inline'`, with `frame-ancestors 'self'`), `X-Content-Type-Options: nosniff`, `Referrer-Policy`, and `X-Frame-Options` across `frontend/nginx.conf` (including `/assets/`).
- **(C) ML Path/Integrity Hardening & Flakiness Batching:** Enforced strict UUID `project_id`, `^[A-Za-z0-9._-]{1,32}$` `version`, resolved `model_dir` jail, and `.sha256` sidecar digest verification before `joblib.load` in `ml/prioritization/prioritizer.py`. Dropped dead constant `code_churn_score` from runtime `FEATURE_COLUMNS` and `DatasetBuilder`. Batched `MLService.evaluate_project_flakiness` into constant grouped SQL queries (`<= 4 SELECTs`). Exposed `model_type`, `is_trained`, `training_data_nature` on ML API responses and added `"provenance": "SIMULATED"` to `ml/benchmark_data/v2_validated/evaluation_results.json`.
- **(D) Docs Gating:** Added `create_app(environment=...)` in `backend/app/main.py` disabling `/docs`, `/redoc`, and `/api/v1/openapi.json` whenever `ENVIRONMENT != "development"` while preserving module-level `unhandled_exception_handler`.

**Verification:**
- Targeted WS6a backend/ML/security tests (`test_ws6a_honesty_and_hardening.py` + `test_ws1_config_hardening.py`): `11 passed in 14.29s`.
- Frontend `tsc && vite build` inside Docker: `✓ 1616 modules transformed`, `✓ built in 9.86s`.
- Nginx live headers & browser verification on `http://127.0.0.1:3000/login`: `200 OK`, full CSP/security headers, `/theme-init.js` & `/assets/*` `200 OK`, zero CSP/console errors (`BROWSER_HOST_FACTS` confirmed `http://127.0.0.1:3000`).
- Full Docker suite BEFORE commit: `610 passed, 4 xfailed, 44 warnings in 353.01s (0:05:53)`.

---

## WS6b-0 — ML HMAC Signing, Self-Hosted Monaco CSP, Single-Flight Refresh & Origin CSRF, Redis Webhook Limiter, Pre-Exec Unit Hash & Provenance Threshold

**Date:** 2026-12-17  
**Commit:** `326e77e`  
**Implemented Items:**
1. **ML HMAC-SHA256 Model Integrity (`backend/app/core/config.py`, `ml/prioritization/prioritizer.py`):** Added `MODEL_SIGNING_KEY` (flagged by `get_startup_security_warnings()` when default/unset, rejected by `validate_production_secrets()` outside development/test/local). Replaced plain `.sha256` sidecars with HMAC-SHA256 `.hmac` sidecars verified via `hmac.compare_digest` before `joblib.load`. Removed obsolete unsigned 7-feature `ml/models/v2_validated/prioritizer_benchmark_suite_validated_v2.0.joblib` (`HeuristicPrioritizerBaseline` / `HeuristicColdStart` fallback remains automatic when no signed project artifact exists). Production `model_dir` must not be writable by the web process.
2. **Self-Hosted Monaco & Hardened CSP (`frontend/nginx.conf`, `frontend/Dockerfile`, `frontend/package.json`, `frontend/src/lib/monacoSetup.ts`, `frontend/src/pages/CodeStudio.tsx`):** Added direct `monaco-editor` (`^0.57.0`) dependency, copied `monaco-editor/min/vs` to `/monaco-vs`, configured `@monaco-editor/react` loader to use `/monaco-vs`, removed `https://cdn.jsdelivr.net` from `script-src` and `style-src`, and added `object-src 'none'`.
3. **Refresh Bootstrap Single-Flight & Loop Guard (`frontend/src/store/authStore.ts`, `frontend/src/services/api.ts`):** Added in-client `inflightRefreshPromise` deduplication and `navigator.locks.request('astra-refresh', ...)` locking, marked retries cleanly via `originalRequest._retry`, guarded `/auth/logout`, and added single-fire `expireSessionOnce()`.
4. **Origin CSRF Validation on Refresh & Logout (`backend/app/api/v1/auth.py`):** Enforced `_verify_csrf_origin` via `Depends` on `/auth/refresh` and `/auth/logout` rejecting disallowed/`"null"`/`""` `Origin` headers against `CORS_ORIGINS` with `403 Forbidden`.
5. **Canonical Webhook Limiter & Redis Counters (`backend/app/core/webhook_crypto.py`):** Added `canonicalize_webhook_project_key` (canonical lowercase UUID or `"invalid"`, capped length) and async `enforce_failed_sig_limit` backed by Redis `INCR` + `EXPIRE` (60s) with bounded `OrderedDict` LRU fallback.
6. **Pre-Exec Unit Hash Persistence & Reset (`engine/execution/unit_test_executor.py`, `backend/app/services/analyzer_service.py`, `backend/app/api/v1/analyzer.py`, `backend/app/schemas/analyzer.py`, `frontend/...`):** Split `prepare_repo_tests` / `run_prepared_tests` and committed `TestSuite.generated_test_sha256` before sandbox execution; added `POST /projects/{project_id}/unit-tests/reset-generated` (`ADMIN`/`DEVELOPER` only); exposed `using_edited_test_file` in `UnitTestRunResponse` and `TestSuitesRunsPanel.tsx`.
7. **ML Real-Row Threshold (`backend/app/services/ml_service.py`):** Required `sample_count >= MIN_REAL_TRAINING_ROWS` (`N = 20`) real rows before `training_data_nature = "REAL"`, returning `"NONE"` or `"SIMULATED"` otherwise.

**Verification:**
- `tests/security/test_ws6b0_hardening.py`: `6 passed` (with failing-first output captured before edits).
- Frontend client auth concurrency test (`frontend/tests/authRefresh.test.mjs` via Node 20): `ALL_AUTH_SINGLE_FLIGHT_TESTS_PASSED`.
- Headless Playwright verification (`mcr.microsoft.com/playwright:v1.50.0-noble`): login, authenticated reload (`/auth/refresh`), `/projects/:id/ide` self-hosted `.monaco-editor` mount (`18` `/monaco-vs/*` assets loaded), `0` CDN requests, `0` CSP violations, `0` page errors, `0` token keys in `localStorage`/`sessionStorage`.
- Full Docker suite BEFORE commit: `616 passed, 4 xfailed, 45 warnings in 370.07s (0:06:10)`.


---

## WS6b — Celery & Redis Resilience, MultiFernet Notifications, Private Repos, DB Indexes & Grouped Queries, Production TLS/Auth Profile, and Hygiene (J1–J4)

**Date:** 2026-12-17  
**Commits:**
- `efc0b68` (`WS6b: Celery resilience & stuck-job reaper, Redis circuit breaker & requirepass, MultiFernet notifications, private repo tokens, migration 0023 & prod compose`)
- `4265702` (`WS6b-J1: remove unused backend/benchmark_apps directory`)
- `1127e66` (`WS6b-J2: remove empty backend/docker-compose.yml`)
- `6b05167` (`WS6b-J3: return HTTP 503 on /health/ready when dependencies offline and fix test_health assertion`)
- `4f01b0e` (`WS6b-J4: ruff F401/F841/E712 hygiene cleanup`)

**Implemented Items:**
- **(E) Celery Resilience, `dispatch_task`, Idempotency & Stuck-Job Reaper + Redis Circuit Breaker:**
  - Configured `task_acks_late=True`, `task_reject_on_worker_lost=True`, `task_time_limit=900`, `task_soft_time_limit=840`, `task_publish_retry=False`, `broker_connection_timeout=2.0`, `broker_connection_retry=False`, `broker_connection_max_retries=0`, `broker_transport_options` (`visibility_timeout=1800`, `socket_timeout=2.0`, `socket_connect_timeout=2.0`, `retry_on_timeout=False`), and `worker_max_tasks_per_child=100` in `backend/app/core/celery_app.py`.
  - Created `backend/app/core/celery_dispatch.py` (`dispatch_task`) running broker publish via `asyncio.wait_for(asyncio.to_thread(...), timeout=4.0)`, short-circuiting immediately when the Redis circuit breaker is open, tripping the circuit on broker failure, marking the DB record `FAILED` with `queue unavailable: ...`, and returning HTTP `503`. Wired across all `.delay(...)` dispatchers (`analyzer_service.py`, `execution_service.py`, `generator.py`, `ml.py`, `regression.py`, `failure_analysis.py`, `webhooks.py`).
  - Added terminal-state idempotency early returns in `analyzer_tasks.py`, `execution_tasks.py`, and `generation_tasks.py`.
  - Added `backend/app/tasks/reaper.py` (`reap_stuck_jobs_async`, `reap_stuck_jobs_task` every 120s in beat schedule, also invoked in `app.main.lifespan` startup).
  - Added `_redis_circuit_open_until` + `trip_redis_circuit()` (8.0s cooldown) and event-loop ID tracking in `backend/app/core/security.py`, wired into `permissions.py`, `webhook_dedupe.py`, and `webhook_crypto.py`.
- **(F) Notification Encryption, MultiFernet Key Rotation & SSRF Pinning:**
  - Added `NOTIFICATION_ENCRYPTION_KEY`, `MultiFernet` comma-separated key parsing for `WEBHOOK_ENCRYPTION_KEY` and `NOTIFICATION_ENCRYPTION_KEY`, legacy `enc_v1:` decryption fallback + re-encryption helper (`reencrypt_notification_channel`), SSRF validation at creation & send time, and IP-pinned HTTPX delivery (`Host`, `sni_hostname`, `follow_redirects=False`) in `SlackNotificationDispatcher` and `TeamsNotificationDispatcher`.
- **(G) Private Repositories (Env-Only Token, RBAC & Redaction):**
  - Added `Project.repo_access_token_encrypted` + `repo_token_configured: bool`, owner/Admin-gated `PUT`/`DELETE /projects/{id}/repo-token` in `projects.py`/`project_service.py`, and env-only `GIT_CONFIG_COUNT` / `GIT_CONFIG_KEY_0` (`http.<scheme>://<host>/.extraheader`) / `GIT_CONFIG_VALUE_0` injection in `GitRepoCloner` for allowlisted HTTPS hosts only, with log/exception redaction and empty-token backward compatibility at clone call sites.
- **(H)/(M) Migration `0023_fk_indexes_and_repo_token` & Grouped Analytics Queries:**
  - Added `index=True` across 46 FK/filter columns in `domain.py` & `canonical.py`; fixed `0001_initial_schema.py` `sa.Enum` -> `postgresql.ENUM(..., create_type=False)` for clean greenfield upgrades.
  - Upgraded both live Postgres and fresh empty DB (`0001 -> 0023`) with clean `alembic check`.
  - Batched `AnalyticsService`: `get_latest_benchmark_matrix` reduced `5 -> 1` SELECT; `get_project_analytics` reduced `11 -> 7` SELECTs.
- **(I)/(K)/(L) Production Compose Profile, Redis Auth (`requirepass`), TLS/HSTS:**
  - Added `--requirepass` + authenticated Redis URLs to `docker-compose.yml` and created `docker-compose.prod.yml`, `backend/Dockerfile.prod`, `.dockerignore`, and `frontend/nginx.prod.conf` (TLSv1.2/1.3, HSTS `max-age=31536000; includeSubDomains`, HTTP->HTTPS 301 redirect, strict production CSP, unpublished Postgres/Redis ports).
- **(J) Hygiene (4 separate commits `J1`..`J4`):**
  - Removed empty `backend/benchmark_apps/` and `.gitignore` entry (`4265702`); removed 0-byte `backend/docker-compose.yml` (`1127e66`); updated `/health/ready` to return HTTP `503` when DB/Redis offline and fixed `test_health.py` `[200, 53]` assertion (`6b05167`); ran `ruff check --fix --select F401,F841,E712 backend engine ml` (`415` safe fixes across 174 files, restoring re-exports in `rate_limit.py` with `# noqa: F401`) (`4f01b0e`).

**Verification:**
- `tests/security/test_ws6b_infra.py`: `9 passed in 3.24s` (after failing-first `8 failed`).
- Live production profile build & startup (`astra_prod_test` on ports `18080`/`18443`): `backend` & `celery_worker` healthy, `postgres` & `redis` ports unpublished, unauth Redis `PING` -> `NOAUTH Authentication required.`, HTTP `301`, HTTPS `200 OK` with `Strict-Transport-Security` & CSP headers.
- Live resilience probes: `docker stop astra_redis` -> `/admin/users` `503` (`1051.7ms` -> `9.8ms` circuit-breaker fast-fail) & `POST /projects/{id}/analyze` `503` (`161.8ms`, DB `ProjectAnalysis.status=FAILED`); `docker kill astra_celery` + `reap_stuck_jobs_async` -> stale `RUNNING` analysis marked `FAILED`; both recovered cleanly on restart.
- Full Docker suite BEFORE `WS6b` commit (`efc0b68`): `625 passed, 4 xfailed, 48 warnings in 447.40s (0:07:27)`.
- `tests/test_health.py`: `3 passed in 1.01s` (after failing-first `1 failed: assert 200 == 503`).
- Full Docker suite AFTER J4 (`4f01b0e`): `626 passed, 4 xfailed, 43 warnings in 352.05s (0:05:52)` (**0 failed**).


---

## WS6c — Celery Role Split, Single Beat Scheduler, Atomic Task Idempotency, Narrow Circuit Breaker, Per-Host Git Basic Auth & Self-Hosted Prod CSP

**Date:** 2026-12-18  
**Commit:** `57cf11a` (`WS6c: Celery role split, single celery_beat, atomic claim & worker-lost, narrow circuit breaker, Git Basic auth & prod CSP`)

**Implemented Items:**
1. **Role-Split Celery Config:** `detect_celery_process_role()` & `configure_celery_for_role()` in `backend/app/core/celery_app.py` (`client` fast-fail publishing vs `worker`/`beat` `broker_connection_retry=True` unlimited retries). Verified live via `docker stop astra_redis` / `docker start astra_redis` without worker restart (`WORKER_STARTED_BEFORE == WORKER_STARTED_AFTER = 2026-12-18T01:49:32.560222158Z`).
2. **Dedicated Single `celery_beat` & Grace-Period Reaper:** Added `celery_beat` service in `docker-compose.yml` & `docker-compose.prod.yml`; `reaper.py` uses `NullPool` per-call async engine (`TASK_TIME_LIMIT_SECONDS = 900`, `STUCK_JOB_GRACE_SECONDS = 60`, total `960s`) and uses `started_at` (with `created_at` fallback). Verified live beat reaping without manual API trigger.
3. **Atomic Task-Start Claim & Worker-Lost Guard:** `analyzer_tasks.py`, `execution_tasks.py`, `generation_tasks.py`, `cicd_service.py`, `webhooks.py` execute atomic SQL `UPDATE ... WHERE status IN (...)` checking `rowcount`; redelivery against `RUNNING`/`PROCESSING` transitions to `FAILED` (`"worker lost..."`) and aborts. Fixed per-call `NullPool` async engines in `cicd_tasks.py`, `ml_tasks.py`, and `regression_tasks.py`.
4. **Narrow Circuit Breaker & 503 Handling:** Scoped `TRANSIENT_QUEUE_ERRORS` & `_TRANSIENT_REDIS_ERRORS` in `celery_dispatch.py`, `security.py`, `permissions.py`, `webhook_crypto.py` strictly to connection/timeout errors; other exceptions re-raise as 500 with `request_id`.
5. **Private-Repo Basic Auth & Dedicated Key:** `build_git_basic_auth_header()` in `engine/analyzer/repo_cloner.py` (`x-access-token`, `x-token-auth`, `oauth2` base64-encoded via `GIT_CONFIG_COUNT/KEY_0/VALUE_0`) with dedicated `REPO_TOKEN_ENCRYPTION_KEY` validator and startup warning in `config.py`. Verified against real local CGI `git-http-backend` Basic auth server & `/proc/<pid>/cmdline` check.
6. **Self-Hosted Prod CSP & Loopback CORS Block:** Bundled `@fontsource/inter` & `@fontsource/jetbrains-mono`; removed Google Fonts & CDN entries; `nginx.prod.conf` uses `connect-src 'self' wss://$http_host`; `Settings.validate_production_secrets` rejects localhost/loopback `CORS_ORIGINS` outside dev/test/local. Verified live via Playwright against TLS `https://prod.astra.local:18443`.
7. **Auth Diagnostics, `.gitignore` & `ruff.toml`:** Documented 3 Playwright `/auth/refresh` calls and `astra_user` schema; ignored host bind-mount stubs (`backend/benchmark_apps/`, `backend/docker-compose*.yml`) in `.gitignore`; added `ruff.toml` (`F401, F841, E712, S, B`) ignoring `E712` only for SQLAlchemy query/model/migration modules.

**Verification:**
- Failing-first `tests/security/test_ws6c_hardening.py`: `7 failed, 5 warnings in 2.71s`.
- Passing security suite (`test_ws6c_hardening.py`, `test_ws6b_infra.py`, `test_ws1_config_hardening.py`): `22 passed, 8 warnings in 7.24s`.
- Full Docker suite BEFORE commit `57cf11a`: `633 passed, 4 xfailed, 46 warnings in 417.65s (0:06:57)` (`0` failed, `0` skipped).


---

## WS7 — Final Verification Gate & Deliverables A, B, C

**Date:** 2026-12-18  
**Commits:** `a42749d` (Deliverable B/C + WS6c log), `f41b4d3` (`NameError` bugfixes), `0147e21` (`requirements-dev.txt`, survivor-killer tests, 70% CI floor)

### 1. Verification Gate Execution Summary (`0147e21`, Docker `astra_backend`)
- **Run #1 (Branch Coverage + 70% CI floor):** `654 passed, 4 xfailed, 46 warnings in 450.82s (0:07:30)` — Overall combined coverage **`75.29%`** (`app/` `69.86%` [74.49% line, 512/1158 branches]; `engine/` non-test `76.82%` [80.76% line, 2056/3138 branches]; `ml/` `47.92%` [48.93% line, 135/308 branches]).
- **Run #2 (Standard):** `654 passed, 4 xfailed, 46 warnings in 371.97s (0:06:11)`
- **Run #3 (Standard):** `654 passed, 4 xfailed, 46 warnings in 384.38s (0:06:24)`
- **Run #4 (Random Order global bucket):** `654 passed, 4 xfailed, 46 warnings in 353.71s (0:05:53)` (**0 failures, 0 skips, 0 flakes**).
- **`astra_sandbox_runner` (`pytest /app/test_sandbox_startup.py`):** `9 passed, 1 warning in 0.70s`.
- **CI Action (`ci/astra-action/test_astra_action.py`):** `2 passed in 0.13s`.
- **PostgreSQL Parity (`astra_ws7_pgtest`):** `322 passed, 1 xfailed, 44 warnings, 1 expected-harness failure` (`test_conftest_blocks_direct_dev_database_session`, which intentionally checks that non-`test` DB names trigger the conftest guard).
- **Static & Security Tools (`/tmp/ws7_tools`):**
  - `bandit` (`app` + `engine` + `ml`, excluding `engine/tests`, 33,356 LOC): `2 High` (intentional `0o777` `junit_out_dir` chmod for uid-10001 sandbox writer), `6 Medium` (`0.0.0.0` string/port check, `ET.parse` on sandbox-isolated JUnit XML, `/tmp/pytest_cache` container CLI arg), `115 Low`.
  - `mypy`: Uncovered 3 real latent `NameError` bugs (`analyzer_service.py` missing `Dict` + stale `exec_result`/`test_run`; `execution.py` missing `HTTPException`; `health_checker.py` missing `Optional`), all fixed in `f41b4d3` with permanent tests.
  - `pip-audit`: `39 known vulnerabilities in 4 packages` (`cryptography 44.0.3`, `pip 24.0`, `setuptools 79.0.1`, `starlette 0.38.6`) — base image / dependency upgrades noted under Residual Risk.
  - `ruff --select S,B,BLE` (incl. tests): `1400` findings; `ruff.toml` on `/app/app /app/engine /app/ml` (container path): `506` findings (`250 B008` FastAPI `Depends()`, `44 S110`, etc.).
  - `vulture --min-confidence 80` & `radon cc -s -n C` ran cleanly and logged top complexity hotspots (`AnalyticsService.get_project_analytics` F-69, `trigger_defect_repair` F-57, `FailureAnalysisService.analyze_run_failures` F-46).
- **Resource Limits & Recall:** `200 × 900 KB` (`919,147 B`/file) scanned in `0.202s` and extracted (`50` contracts cap) in `15.982s` (`peak_rss_mb=31.3 MiB`); `300 MB` blob clone aborted cleanly by size watchdog (`50 MB` limit) in `14.13s` (`dest_exists=False`); `benchmark_apps` recall `47/51 (92.2% overall)`, `47/47 (100% direct)`.
- **Mutation Spot-Check (`/tmp/ws7_mut`, 18 targeted mutants across 6 modules):** Initial `12/18` (`66.7%`) killed; after adding survivor-killer tests (`test_ws7_kill_surviving_mutants_path_conftest_ssrf` in `0147e21`), **`15/18` (`83.3%`)** killed (remaining 3 are equivalent/redundant belt-and-suspenders guards).
- **Live Failure Injection:** Verified `docker stop astra_redis` (`503` admin/analyze + circuit breaker `22ms` + DB `FAILED`, reads `200`), `docker stop astra_postgres` (`503` readiness, generic `500`), `docker stop astra_sandbox_runner` (`503` unit-tests, DB `FAILED`, `0` orphan containers), and `docker kill astra_celery` (`RUNNING` row reaped to `FAILED` automatically by `celery_beat`).
- **Linux/WSL2 Mock-Network Probe (`astra_sandbox_net`):** Internal Compose DNS (`postgres`, `redis`, `backend`, `sandbox_runner`, `docker_socket_proxy`) failed with `gaierror`; direct RFC1918 bridge IPs (`172.28.0.2:5432`, `172.28.0.3:6379`), `host.docker.internal`, and external DNS (`1.1.1.1:53`) connected (`172.28.0.4:8000` timed out).
- **Deliverables B & C:** Seeded PostgreSQL `0018_soft_deletes -> 0023_fk_indexes_and_repo_token` + `downgrade -1` + `upgrade head` + `alembic check` clean; `docs/UPGRADE_NOTES.md`, `.env.example`, `backend/requirements-dev.txt`, `.github/workflows/ci.yml`, and `backend/tests/security/test_ws7_upgrade_and_env.py` (`21 passed`).
