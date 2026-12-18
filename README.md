# ASTRA — Automated Software Testing, Prioritization & Repair Platform

ASTRA is a containerized full-stack platform for static repository analysis, API/contract test synthesis, isolated sandbox test execution, ML-based test prioritization, failure attribution, and Automated Program Repair (APR) with optional Google Gemini synthesis and human-gated Pull Request dispatch.

---

## Key Capabilities

- **Polyglot Code & Endpoint Analysis (`engine/analyzer/`):** Scans repositories with symlink/size/ignore guards, parses Python AST and JS/TS sources, extracts FastAPI/Flask/Express/NestJS API endpoints, builds a dependency & call knowledge graph, and extracts function contracts.
- **Test Synthesis & Black-Box Execution (`engine/generator/`, `engine/executor/`):** Synthesizes synthetic API and contract/smoke unit suites (`UnitTestSynthesizer`) and executes targets under SSRF validation (`SSRFProtector`), DNS pinning, and redirect blocking.
- **Isolated Sandbox Execution (`sandbox_runner/`):** Runs untrusted repository code, unit tests, APR regression checks, and mock API servers in ephemeral non-root Docker containers through `docker_socket_proxy` with dropped capabilities, memory/PID limits, read-only test overlays, and zero external egress.
- **ML Test Prioritization (`ml/`):** Ranks regression tests using trained XGBoost models signed with HMAC-SHA256 (`MODEL_SIGNING_KEY`), falling back cleanly to heuristic cold-start ordering when no model is present.
- **Automated Program Repair (`engine/repair/`):** Combines AST pinpointing, deterministic repair mutators, optional single-provider Google Gemini synthesis (`GEMINI_API_KEY`), strict `PatchValidator` AST/path guards, and `ZeroObservedRegressionGate` JUnit XML (`defusedxml`) verification before human PR approval.
- **Async Operations & Web UI (`backend/`, `frontend/`):** FastAPI async API backed by PostgreSQL 16 + Redis 7 + Celery worker/beat (including stuck-job and orphan-workspace reaping), paired with a React + TypeScript + Vite + self-hosted Monaco Code Studio frontend.

---

## Repository Structure

```text
.
├── backend/                # FastAPI API, SQLAlchemy models, Alembic migrations, Celery tasks & tests
├── engine/                 # Static analysis, test generation, SSRF/sandbox clients, APR pipeline
├── frontend/               # React 18 / TypeScript / Vite UI & nginx configs
├── sandbox_runner/         # Isolated container execution & mock-server service
├── ml/                     # XGBoost feature extraction, training pipeline & benchmark data
├── benchmark_apps/         # Intentionally buggy benchmark services for APR validation
├── ci/                     # GitHub Actions integration helper (astra-action)
├── docs/                   # Project report, upgrade notes, and fix-phase log
├── scratch/                # Runtime scratch & APR worktree storage (gitignored except .gitkeep)
├── docker-compose.yml      # Local/development multi-service Docker Compose stack
├── docker-compose.prod.yml # Production Docker Compose stack with TLS nginx & hardened network
├── Makefile                # Convenience Docker, migration, test, and cleanup targets
├── ruff.toml               # Ruff linter configuration
└── .env.example            # Environment variable template
```

---

## Tech Stack

- **Backend & Workers:** Python 3.11, FastAPI (`>=0.168.3`), SQLAlchemy 2 (asyncpg / Alembic), PostgreSQL 16, Redis 7, Celery (worker + beat), `defusedxml`, `cryptography` (`>=51.0.1`).
- **Execution Sandbox:** Ephemeral Docker containers managed via `sandbox_runner` + pinned `docker-socket-proxy`.
- **Frontend:** React 18, TypeScript, Vite, Tailwind CSS, Zustand, `@monaco-editor/react` + self-hosted `monaco-editor`.
- **ML & AI:** XGBoost, scikit-learn, joblib, Google Gemini API (`GEMINI_API_KEY`).

---

## Quick Start (Docker)

### 1. Configure Environment

```bash
cp .env.example .env
```

Review `.env` and set strong values before non-development use (especially `POSTGRES_PASSWORD`, `REDIS_PASSWORD`, `JWT_SECRET`, `SANDBOX_SERVICE_TOKEN`, `WEBHOOK_ENCRYPTION_KEY`, `NOTIFICATION_ENCRYPTION_KEY`, `REPO_TOKEN_ENCRYPTION_KEY`, `MODEL_SIGNING_KEY`, and optionally `GEMINI_API_KEY`).

### 2. Build and Start the Stack

```bash
docker compose up -d --build
docker compose exec backend alembic upgrade head
```

Or using `Makefile`:

```bash
make up
make migrate
```

### 3. Access Services

- **Frontend UI:** `http://localhost:3000`
- **Backend API:** `http://localhost:8000` (health probes at `/health` and `/health/ready`; interactive docs enabled in `development` mode at `/docs`)

---

## Running Tests & Security Checks

Run the full backend + engine test suite inside the `backend` container:

```bash
docker compose exec -T -e PYTHONPATH=/app backend python -m pytest tests/ engine/tests/ -q --tb=short
```

Run with CI branch coverage floors (`app >= 70%`, `engine >= 75%`):

```bash
docker compose exec -T -e PYTHONPATH=/app backend sh -c "
  python -m pytest tests/ engine/tests/ --cov=app --cov=engine --cov-branch --cov-report= -q --tb=short &&
  coverage report --include='app/*' --fail-under=70 --precision=2 &&
  coverage report --include='engine/*' --fail-under=75 --precision=2
"
```

Run `sandbox_runner` startup and socket-proxy checks:

```bash
docker compose exec -T sandbox_runner pytest /app/test_sandbox_startup.py -v
```

Run dependency vulnerability audit (`pip-audit`, configured in [.github/workflows/ci.yml](file:///d:/Astra/.github/workflows/ci.yml)):

```bash
docker compose exec -T backend pip-audit --vulnerability-service osv --progress-spinner off
```

---

## Production Notes

- Use [docker-compose.prod.yml](file:///d:/Astra/docker-compose.prod.yml) with TLS certificates mounted under `ASTRA_TLS_CERT_DIR` (`tls.crt` / `tls.key`), `ENVIRONMENT=production`, and unique non-default secrets.
- See [docs/UPGRADE_NOTES.md](file:///d:/Astra/docs/UPGRADE_NOTES.md) for migration and key-rotation operational details.
