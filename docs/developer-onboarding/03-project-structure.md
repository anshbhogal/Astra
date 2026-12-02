# 03 — Project Folder Structure

Welcome to Chapter 3! One of the biggest challenges for a new developer is opening a large codebase and not knowing where to look. In this chapter, we provide a complete, clear tour of ASTRA's actual repository structure.

---

## 1. High-Level Repository Layout

Here is the top-level tree of ASTRA:

```text
ASTRA/
├── backend/            # FastAPI web server, database models, schemas, and Celery tasks
│   ├── app/            # Main application source code
│   ├── tests/          # Backend unit, integration, and security tests (39 test files)
│   ├── Dockerfile      # Container build recipe for the backend service
│   └── alembic.ini     # Database migration configuration
├── engine/             # The standalone core engine: AST analysis, test generation, APR
│   ├── analysis/       # Failure classification, stacktrace parsing, and fault localization
│   ├── analyzer/       # Static code analyzer, AST extractors, and knowledge graphs
│   ├── generator/      # Automated test synthesizers (boundary, combinatorial, pytest)
│   ├── execution/      # Sandbox clients and test executors
│   ├── repair/         # Automated Program Repair (mutators, patch validation, regression gate)
│   ├── intelligence/   # Google Gemini LLM provider and prompt templates
│   ├── regression/     # Selective regression test selectors and git diff parsers
│   ├── cicd/           # GitHub webhook adapters, HMAC validators, and PR commenters
│   └── tests/          # Engine unit and integration tests (42 test files)
├── ml/                 # Machine learning pipeline for test prioritization
│   ├── prioritization/ # XGBoost ranking model and baseline evaluators
│   ├── dataset/        # Historical feature extraction and temporal splitting
│   ├── flakiness/      # Markov state machine for flaky test quarantine
│   └── models/         # Serialized trained model artifacts (.joblib)
├── frontend/           # Modern web dashboard built with React 18, Vite, and TailwindCSS
│   ├── src/            # Components, pages, API clients, and state stores
│   ├── package.json    # Frontend dependencies and npm scripts
│   └── vite.config.ts  # Vite build configuration
├── sandbox_runner/     # Ephemeral isolated execution service for untrusted test code
│   ├── main.py         # FastAPI runner daemon managing containerized execution
│   └── Dockerfile      # Dedicated sandbox container image
├── benchmark_apps/     # 4 realistic benchmark microservices (Auth, Banking, Ecommerce, Student)
├── docs/               # Technical specifications, planning records, and onboarding guides
├── docker-compose.yml  # Multi-container orchestration definition (6 core services)
├── .env.example        # Environment variable template with safe defaults
└── pytest.ini          # Test runner configuration and discovery patterns
```

---

## 2. Deep Dive: `backend/app/` (The Web Application Layer)

The `backend/app` directory contains the FastAPI web service that powers the REST API and coordinates background processing.

```text
backend/app/
├── main.py             # FastAPI entrypoint, middleware, CORS, and route registration
├── api/                # API router controllers (endpoints)
│   └── v1/             # Version 1 REST endpoints (17 distinct routers)
├── core/               # Application settings, security, RBAC, and Celery setup
├── db/                 # Database connection sessions and Alembic migrations
├── models/             # SQLAlchemy database tables (ORM definitions)
├── schemas/            # Pydantic validation models (request/response shapes)
├── services/           # Business logic layer connecting APIs to models and engine
└── tasks/              # Celery asynchronous background tasks
```

### Detailed File Guide for `backend/app/`

#### 1. `main.py`
* **What is it?** The main application entrypoint.
* **Responsibility:** Creates the FastAPI app instance, configures CORS origins, sets up global exception handlers, and includes all 17 sub-routers under the `/api/v1` prefix.
* **Why ASTRA needs it:** Without this file, there is no web server running.
* **Interacts with:** All router files in `api/v1/`, `core/config.py`, and database session middleware.
* **When to touch it:** When adding a new top-level API router, registering global middleware, or modifying CORS policy.

#### 2. `core/config.py`
* **What is it?** The centralized settings file powered by Pydantic's `BaseSettings`.
* **Responsibility:** Reads environment variables from the `.env` file (e.g., `DATABASE_URL`, `JWT_SECRET`, `GEMINI_API_KEY`, `GEMINI_MODEL`).
* **Why ASTRA needs it:** Prevents hardcoding database passwords, secrets, or API keys in code.
* **Interacts with:** Docker environment, `.env`, and every file needing configuration.
* **When to touch it:** When introducing a new environment variable or changing default configuration values.

#### 3. `core/security.py` & `core/rbac.py`
* **What is it?** Authentication and authorization logic.
* **Responsibility:** Generates and verifies JSON Web Tokens (JWT), hashes passwords with bcrypt, checks token expiration (15-minute TTL), and enforces Role-Based Access Control (`UserRole.ADMIN`, `DEVELOPER`, `TESTER`, `VIEWER`).
* **Why ASTRA needs it:** Ensures unauthenticated visitors cannot access projects, and viewers cannot trigger repairs.
* **Interacts with:** `api/v1/auth.py`, `models/domain.py`, and API route dependency injections (`Depends(get_current_user)`).
* **When to touch it:** When updating password rules, token expiry policies, or adding permission decorators.

#### 4. `core/celery_app.py`
* **What is it?** Asynchronous background worker configuration.
* **Responsibility:** Connects Celery to Redis as the message broker (`redis://redis:6379/0`) and result backend.
* **Why ASTRA needs it:** Long operations (like compiling test suites or cloning repos) cannot block the HTTP thread.
* **Interacts with:** `tasks/*.py` and Redis.
* **When to touch it:** When tweaking task timeouts, concurrency limits, or queue routing.

#### 5. `models/domain.py` & `models/canonical.py`
* **What is it?** Database table definitions written in SQLAlchemy.
* **Responsibility:** Defines the schema of every table in PostgreSQL:
  * `domain.py`: User, Project, ProjectMember, ProjectAnalysis, TestSuite, TestCase, TestRun, FailureAnalysisModel, etc.
  * `canonical.py`: Enterprise Gen 2 tables (Workspace, G2Defect, G2RepairJob, G2RepairCandidate, G2RepairVerification, G2RepairPullRequest).
* **Why ASTRA needs it:** Translates Python object attributes directly to PostgreSQL table columns.
* **Interacts with:** PostgreSQL, Alembic migrations, and SQLAlchemy `AsyncSession`.
* **When to touch it:** When adding new database fields or creating a new table.

#### 6. `schemas/`
* **What is it?** Pydantic validation schemas.
* **Responsibility:** Validates incoming JSON bodies (e.g., ensuring `email` is a valid email format) and formats outgoing JSON responses.
* **Why ASTRA needs it:** Protects the database against malformed data and automatically generates OpenAPI/Swagger schemas.
* **Interacts with:** `api/v1/*.py` route definitions.
* **When to touch it:** When changing the JSON structure of an API request or response.

#### 7. `services/`
* **What is it?** The business logic service layer.
* **Responsibility:** Implements core business rules (e.g., `project_service.py`, `analysis_service.py`, `sandbox_server_service.py`).
* **Why ASTRA needs it:** Keeps API route controllers thin by moving multi-step database and engine logic into reusable service classes.
* **Interacts with:** `models/`, `api/v1/`, and `engine/`.
* **When to touch it:** When modifying business workflows or changing how data is processed before saving to the database.

#### 8. `tasks/`
* **What is it?** Celery task definitions.
* **Responsibility:** Functions decorated with `@celery_app.task` (e.g., `run_repository_analysis`, `execute_test_suite_task`).
* **Why ASTRA needs it:** Executes heavy workloads asynchronously in the `astra_celery` container.
* **Interacts with:** `engine/`, `services/`, and Redis.
* **When to touch it:** When modifying background worker job arguments or error retry rules.

---

## 3. Deep Dive: `engine/` (The Core Autonomous Engine)

The `engine` folder is the technological heart of ASTRA. It is deliberately designed to be decoupled from web frameworks so it can run independently.

```text
engine/
├── analysis/       # Triage, stacktrace parsers, and spectrum-based fault localization
├── analyzer/       # Static code analyzer, AST parsing, and Knowledge Graph extraction
├── generator/      # Automated test synthesizers (boundary, combinatorial, mock, unit)
├── execution/      # SandboxClient and unit test execution runners
├── repair/         # Automated Program Repair (mutators, patch validation, regression gate)
├── intelligence/   # Google Gemini provider and structured output parsers
├── regression/     # Selective test selection algorithms and git diff parsers
└── cicd/           # GitHub webhook event models, HMAC verification, and PR commenters
```

### Detailed Component Guide for `engine/`

#### 1. `engine/analyzer/parsers/python_ast.py`
* **Responsibility:** Uses Python's built-in `ast` module to statically parse source code files. Extracts functions, classes, decorators, docstrings, imports, and route decorators without executing the file.
* **Why ASTRA needs it:** Discovers all API endpoints and functions in a user's repository safely.
* **When to touch it:** When supporting new Python language features (like newer pattern matching syntax).

#### 2. `engine/generator/suite_generator.py` & `unit_test_synthesizer.py`
* **Responsibility:** Generates test inputs, combinatorial parameter values, boundary edge cases, and synthesizes runnable `pytest` test files.
* **Why ASTRA needs it:** Provides automated test coverage for codebases that lack tests.
* **When to touch it:** When adding new test generation strategies or improving generated assertion quality.

#### 3. `engine/execution/sandbox_client.py`
* **Responsibility:** Sends test execution commands to the isolated `sandbox_runner` service over internal HTTP (`http://sandbox_runner:8001/execute`). If the runner is unreachable, falls back to isolated local subprocess execution.
* **Why ASTRA needs it:** Prevents untrusted test code from compromising the main web server.
* **When to touch it:** When adjusting execution timeouts or sandbox runner HTTP headers.

#### 4. `engine/repair/service.py` & `engine/repair/mutators/`
* **Responsibility:** Orchestrates Automated Program Repair (APR). Applies preconditioned deterministic mutators:
  * `null_guard.py`: Inserts `if item is None: return ...` safe-guards for `AttributeError` and `if b == 0: return ...` for `ZeroDivisionError`.
  * `key_error_guard.py`: Transforms `dict[k]` into safe `.get(k)` lookups for `KeyError`.
  * `boundary_guard.py`: Protects against index out-of-bounds `IndexError`.
  * `http_wrapper.py`: Wraps unhandled runtime crashes in appropriate HTTP exception responses.
* **Why ASTRA needs it:** Fixes the most common classes of software crashes automatically in milliseconds.
* **When to touch it:** When adding support for a new class of deterministic bug mutators.

#### 5. `engine/repair/patch_validator.py`
* **Responsibility:** Parses generated unified diffs, checks AST syntax validity, ensures modified lines stay within allowed function scopes, and verifies that the patch does not tamper with test files.
* **Why ASTRA needs it:** Prevents malformed or malicious patches from entering verification.
* **When to touch it:** When tightening patch safety policies.

#### 6. `engine/repair/regression_gate.py`
* **Responsibility:** Implements the mathematical `ZeroObservedRegressionGate`. Runs the full regression suite on candidate patches and calculates ranking scores based on adequacy, safety, minimality, and complexity delta.
* **Why ASTRA needs it:** Guarantees that an automated patch cannot be approved if it breaks existing tests.
* **When to touch it:** When tuning candidate ranking score weights.

#### 7. `engine/intelligence/providers/gemini.py`
* **Responsibility:** Client driver for Google Gemini. Transmits requests via `x-goog-api-key` headers, enforces structured JSON schema outputs, strips markdown code fences (````json ... ````), and handles HTTP 429 rate limits gracefully.
* **Why ASTRA needs it:** Provides semantic code understanding and repair synthesis when deterministic rules are insufficient.
* **When to touch it:** When updating supported Gemini model names or prompt engineering templates.

---

## 4. Deep Dive: `ml/` (Machine Learning Prioritizer)

The `ml/` directory contains ASTRA's offline test prioritization engine.

```text
ml/
├── prioritization/
│   ├── prioritizer.py          # XGBoost test prioritization model loader and predictor
│   ├── evaluator.py            # APFD (Average Percentage of Faults Detected) calculator
│   └── baseline.py             # Heuristic baseline comparator
├── dataset/
│   ├── builder.py              # Extracts 7 historical features from test runs
│   └── temporal_split.py       # Enforces strict temporal partitioning to prevent leakage
├── flakiness/
│   └── state_machine.py        # 4-state Markov chain (PASSING, FLAKY, QUARANTINED, HEALED)
└── models/
    └── prioritizer_*.joblib    # Serialized scikit-learn / XGBoost model artifacts
```

* **`prioritizer.py`:** Loads serialized XGBoost models and scores tests using 7 features (failure rates, transition entropy, latency, severity, churn).
* **`evaluator.py`:** Calculates the academic APFD metric to prove how much faster tests catch bugs under ML ordering compared to random ordering.
* **When to touch it:** When retraining models, adding new features, or evaluating prioritization on new benchmark datasets.

---

## 5. Deep Dive: `frontend/src/` (The User Interface)

The web frontend is written in TypeScript using React 18, Vite, and TailwindCSS.

```text
frontend/src/
├── App.tsx                     # Main React router and layout container
├── main.tsx                    # React DOM root entrypoint
├── pages/                      # Full-page views
│   ├── DashboardOverview.tsx   # System overview and quick project metrics
│   ├── ProjectsList.tsx        # Project list and creation modal
│   ├── ProjectDetail.tsx       # Single project view (analysis, test suites, defects)
│   ├── DefectDashboard.tsx     # Triage list of detected defects and auto-repair triggers
│   ├── CodeStudio.tsx          # In-browser developer IDE and file editor
│   ├── AdminDashboard.tsx      # User management and registration approval
│   └── BenchmarkEvaluationPage.tsx # ML prioritization benchmark charts
├── components/                 # Reusable UI widgets
│   ├── LLMConfigDrawer.tsx     # Gemini provider configuration drawer
│   ├── RootCauseInspectorModal.tsx # AST root-cause explanation modal
│   ├── SpatialTestExecutionVisualizer.tsx # Real-time visual test run grid
│   └── KnowledgeGraphVisualizer.tsx # Interactive code dependency graph
├── services/api.ts             # Axios HTTP client with JWT interceptors
└── store/                      # Zustand state management
    ├── authStore.ts            # Current logged-in user, JWT token, and role
    └── themeStore.ts           # Dark/light theme state
```

* **When to touch it:** When adding a new dashboard page, improving user experience, or adding new visual telemetry charts.

---

## 6. Root Configuration Files

| File | Responsibility |
|---|---|
| `docker-compose.yml` | Declares all 6 containerized services (`backend`, `celery_worker`, `frontend`, `postgres`, `redis`, `sandbox_runner`), their port bindings, volume mounts, and network isolation. |
| `.env.example` | Template containing all required environment variables with safe defaults. Copied to `.env` during local setup. |
| `pytest.ini` | Configures pytest test discovery paths (`tests/`, `engine/tests/`), asyncio strict mode, and warning filters. |
| `backend/Dockerfile` | Defines the Python 3.11 Debian slim base image, installs system packages (`curl`, `git`), installs Python requirements, and sets non-root user `appuser:1000`. |
| `sandbox_runner/Dockerfile` | Builds the isolated sandbox runner service that manages ephemeral Docker execution. |

---

**Next Up:** In [Chapter 4: System Architecture](04-system-architecture.md), we will visualize how all these components communicate using clear architectural diagrams!
