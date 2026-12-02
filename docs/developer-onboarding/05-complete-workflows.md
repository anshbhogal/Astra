# 05 — Complete System Workflows

Welcome to Chapter 5! In this chapter, we break down each of ASTRA's 13 core operational workflows. 

For every workflow, you will learn:
* What it does and why it exists.
* The initiating component and API endpoint.
* The underlying services, database models, and engine modules involved.
* The exact result returned.
* The specific files a developer should inspect to understand or debug it.

---

## Workflow A: Authentication and Role-Based Access Control (RBAC)

* **What it does:** Authenticates users, issues secure short-lived JSON Web Tokens (15-minute TTL), sets HTTP-only refresh cookies, and enforces role permissions across all protected endpoints.
* **Why it exists:** Prevents unauthorized access and guarantees that users only perform actions permitted by their role (`ADMIN`, `DEVELOPER`, `TESTER`, `VIEWER`).
* **Triggered by:** User entering credentials on the login page (`frontend/src/pages/Login.tsx`).
* **API Endpoints:**
  * `POST /api/v1/auth/login` (User login, token issuance)
  * `POST /api/v1/auth/register` (User registration, sets `is_approved=False` pending admin approval)
  * `POST /api/v1/auth/logout` (Blacklists token in Redis and clears cookie)
  * `GET /api/v1/auth/me` (Fetches current user profile)
* **Services Involved:** `auth_service.py`, `core/security.py`, `core/rbac.py`.
* **Database Models:** `User` (`domain.py`), `AuditLog`.
* **Flow:**
  1. User submits email and password.
  2. `auth_service.py` fetches the user from PostgreSQL and verifies the bcrypt password hash.
  3. Checks `user.is_active` and `user.is_approved`. (Unapproved users are blocked).
  4. Encodes a JWT containing `sub` (user ID), `role`, `token_version`, and 15-minute expiration timestamp.
  5. Stores session state and returns the access token.
* **Files to Inspect:**
  * [`backend/app/api/v1/auth.py`](file:///d:/Astra/backend/app/api/v1/auth.py)
  * [`backend/app/core/security.py`](file:///d:/Astra/backend/app/core/security.py)
  * [`backend/app/core/rbac.py`](file:///d:/Astra/backend/app/core/rbac.py)

---

## Workflow B: Project and Repository Management

* **What it does:** Manages projects, assigns developer memberships, validates Git repository URLs, and enforces multi-tenant project isolation.
* **Why it exists:** Isolates source code, test suites, and defects so that developers assigned to Project A cannot inspect or modify Project B.
* **Triggered by:** Developer clicking "Create Project" or selecting a project from the project list.
* **API Endpoints:**
  * `POST /api/v1/projects` (Create project)
  * `GET /api/v1/projects` (List assigned projects)
  * `GET /api/v1/projects/{project_id}` (Fetch single project details)
  * `POST /api/v1/projects/{project_id}/members` (Assign developer to project)
* **Services Involved:** `project_service.py`.
* **Database Models:** `Project`, `ProjectMember`, `User` (`domain.py`).
* **Files to Inspect:**
  * [`backend/app/api/v1/projects.py`](file:///d:/Astra/backend/app/api/v1/projects.py)
  * [`backend/app/services/project_service.py`](file:///d:/Astra/backend/app/services/project_service.py)

---

## Workflow C: Repository Analysis (AST Code Understanding)

* **What it does:** Statically inspects a repository to discover all API routes, HTTP methods, function signatures, docstrings, imports, and dependencies.
* **Why it exists:** ASTRA cannot generate accurate tests unless it understands what routes exist, what parameters they accept, and what service functions they call.
* **Triggered by:** Developer clicking "Run Analysis" or automatic repository onboarding.
* **API Endpoints:**
  * `POST /api/v1/projects/{project_id}/analyze` (Enqueues background analysis)
  * `GET /api/v1/projects/{project_id}/analysis` (Fetches analysis status & metrics)
  * `GET /api/v1/projects/{project_id}/endpoints` (Lists discovered HTTP endpoints)
  * `GET /api/v1/projects/{project_id}/graph` (Fetches module dependency knowledge graph)
* **What is an AST?** An **Abstract Syntax Tree (AST)** is a tree representation of source code produced by a compiler. Instead of treating code as raw text, an AST represents code as structured objects (FunctionDef, Return, If, Assign).
  ```python
  # Example Python Code
  def calculate_tax(income):
      return income * 0.15
  ```
  In an AST, this is parsed into:
  ```text
  Module
    └── FunctionDef (name="calculate_tax", args=["income"])
          └── Return
                └── BinOp (left="income", op=Mult, right=0.15)
  ```
  ASTRA inspects this tree to extract endpoints without running untrusted code!
* **Services & Engine Modules:** `analyzer_service.py`, `analyzer_tasks.py`, `engine/analyzer/parsers/python_ast.py`, `engine/analyzer/knowledge_graph.py`.
* **Database Models:** `ProjectAnalysis`, `DiscoveredEndpoint`.
* **Files to Inspect:**
  * [`backend/app/api/v1/analyzer.py`](file:///d:/Astra/backend/app/api/v1/analyzer.py)
  * [`engine/analyzer/parsers/python_ast.py`](file:///d:/Astra/engine/analyzer/parsers/python_ast.py)

---

## Workflow D: Automated Test Generation

* **What it does:** Synthesizes executable test suites for discovered endpoints using boundary analysis, combinatorial permutations, and schema inference.
* **Why it exists:** Provides high-coverage test suites automatically, finding edge-case crashes before users do.
* **Triggered by:** Developer clicking "Generate Tests" for a project or endpoint.
* **API Endpoints:**
  * `POST /api/v1/generator/projects/{project_id}/suites` (Generate test suite)
  * `GET /api/v1/generator/projects/{project_id}/suites` (List test suites)
* **Deterministic vs. AI Generation:**
  * **Deterministic Generation (Default):** Generates boundary edge cases (min/max integers, empty strings, null values, unicode strings) and pairwise combinations with 100% mathematical reproducibility.
  * **AI-Assisted Generation:** Uses Gemini to synthesize complex semantic business scenarios when requested.
* **Engine Modules:** `engine/generator/suite_generator.py`, `engine/generator/data_generators/`, `engine/generator/unit_test_synthesizer.py`.
* **Database Models:** `TestSuite`, `TestCase` (`domain.py`).
* **Files to Inspect:**
  * [`backend/app/api/v1/generator.py`](file:///d:/Astra/backend/app/api/v1/generator.py)
  * [`engine/generator/suite_generator.py`](file:///d:/Astra/engine/generator/suite_generator.py)

---

## Workflow E: Isolated Sandbox Execution

* **What it does:** Executes generated test suites or mock server containers in an isolated execution sandbox.
* **Why it exists:** Running code sent by users or cloned from external Git repositories is inherently dangerous. If untrusted code executes on the host server, it could steal database credentials, delete files, or fork-bomb the CPU.
* **Architecture:**
  * `engine/execution/sandbox_client.py` sends execution payloads to the internal runner `http://sandbox_runner:8001/execute`.
  * `sandbox_runner/main.py` enforces constraints: non-root user (`10001:10001`), read-only root filesystem, hard timeouts (e.g. 30s), dropped Linux capabilities (`cap_drop=["ALL"]`), and memory quotas.
* **Verified vs. Unverified Status:**
  * **Verified:** SandboxClient fallback execution, timeout containment (exit code 124), live HTTP communication with `sandbox_runner`, and mock server lifecycle management.
  * **Unverified:** Physical kernel cgroup enforcement (512MB OOM termination), PID limits under fork bombs, and physical network egress blocking (`network_mode="none"`) were not actively executed in the test suite due to missing `docker` Python SDK inside the backend test container.
* **Files to Inspect:**
  * [`engine/execution/sandbox_client.py`](file:///d:/Astra/engine/execution/sandbox_client.py)
  * [`sandbox_runner/main.py`](file:///d:/Astra/sandbox_runner/main.py)

---

## Workflow F: Defect Detection and Triage

* **What it does:** Captures test execution failures, extracts traceback stack traces, fingerprints the failure, and groups identical crashes into canonical defects.
* **Why it exists:** If a broken database function causes 50 different tests to fail, developers shouldn't have to triage 50 separate bugs. ASTRA clusters them into a single root defect.
* **API Endpoints:**
  * `GET /api/v1/failure-analysis/projects/{project_id}/defects` (List defects)
  * `GET /api/v1/failure-analysis/defects/{defect_id}` (Fetch defect details)
* **Engine Modules:** `engine/triage/defect_clustering.py` (SHA-256 fingerprinting), `engine/analysis/classifier.py`.
* **Database Models:** `FailureAnalysisModel`, `G2Defect`, `DefectClusterModel`.
* **Files to Inspect:**
  * [`backend/app/api/v1/failure_analysis.py`](file:///d:/Astra/backend/app/api/v1/failure_analysis.py)
  * [`engine/analysis/classifier.py`](file:///d:/Astra/engine/analysis/classifier.py)

---

## Workflow G: Root Cause Analysis (Fault Localization)

* **What it does:** Traces an unhandled exception backwards through the call stack to identify the exact line of source code responsible for the crash.
* **Why it exists:** Error traces often point to framework boilerplate rather than the developer's actual mistake. Root Cause Analysis pinpoints the origin statement.
* **Engine Modules:** `engine/analysis/localization.py`, `engine/analysis/root_cause_analyzer.py`, `engine/repair/ast_pinpointer.py`.
* **Files to Inspect:**
  * [`engine/analysis/root_cause_analyzer.py`](file:///d:/Astra/engine/analysis/root_cause_analyzer.py)
  * [`engine/repair/ast_pinpointer.py`](file:///d:/Astra/engine/repair/ast_pinpointer.py)

---

## Workflow H: Automated Program Repair (APR)

* **What it does:** Automatically synthesizes a source code diff to fix a defect, validates patch syntax and scope, executes regression tests, and prepares a GitHub Pull Request upon human approval.
* **Why it exists:** Automates repetitive bug-fixing tasks while guaranteeing zero regressions.
* **API Endpoints:**
  * `POST /api/v1/repair/defects/{defect_id}/trigger` (Triggers repair job)
  * `GET /api/v1/repair/jobs/{job_id}` (Fetches job status)
  * `GET /api/v1/repair/defects/{defect_id}/candidates` (Lists synthesized candidate patches)
  * `POST /api/v1/repair/candidates/{candidate_id}/authorize-pr` (Human approval gate)
  * `POST /api/v1/repair/webhooks/github/pr-merged` (Closed-loop webhook on GitHub merge)
* **Deterministic-First Principle:**
  1. `NullSafetyGuardMutator`: Fixes `AttributeError` (NoneType dereferences) and `ZeroDivisionError`.
  2. `KeyErrorGuardMutator`: Fixes dictionary key errors.
  3. `BoundaryConditionMutator`: Fixes index bounds errors.
  4. `HttpExceptionWrapperMutator`: Wraps unexpected 500 crashes into clean HTTP responses.
  5. **Gemini LLM Synthesis:** Called only if deterministic mutators fail to produce a plausible fix.
  6. **Zero-Observed-Regression Gate:** Executes regression tests; rejects patch if any test fails.
* **Database Models:** `G2Defect`, `G2RepairJob`, `G2RepairCandidate`, `G2RepairVerification`, `G2RepairPullRequest`.
* **Files to Inspect:**
  * [`backend/app/api/v1/repair.py`](file:///d:/Astra/backend/app/api/v1/repair.py)
  * [`engine/repair/service.py`](file:///d:/Astra/engine/repair/service.py)
  * [`engine/repair/regression_gate.py`](file:///d:/Astra/engine/repair/regression_gate.py)

---

## Workflow I: Machine Learning Test Prioritization (XGBoost)

* **What it does:** Reorders the test execution queue so that tests with the highest probability of detecting bugs run first.
* **Why it exists:** In large test suites, finding bugs in the first 2 minutes instead of waiting 45 minutes saves hours of developer time and CI compute costs.
* **How It Works:**
  1. `ml/dataset/builder.py` extracts 7 historical features for each test:
     * `historical_failure_rate_prev`: Lifetime failure frequency.
     * `recent_failure_rate_5runs`: Failure rate in the last 5 test runs.
     * `transition_entropy_prev`: State transition volatility (flakiness signal).
     * `avg_latency_prev_ms`: Average execution duration.
     * `latency_std_prev_ms`: Execution time variance.
     * `category_severity_weight`: Severity weight of the endpoint under test.
     * `code_churn_score`: Number of recent Git lines modified in the tested module.
  2. The trained **XGBoost** model (`XGBClassifier`) predicts failure probabilities.
  3. Tests are sorted descending by failure probability.
* **API Endpoints:**
  * `POST /api/v1/ml/projects/{project_id}/prioritize` (Returns prioritized test IDs)
  * `GET /api/v1/benchmarks/prioritization/metrics` (Fetches APFD benchmark metrics)
* **Files to Inspect:**
  * [`ml/prioritization/prioritizer.py`](file:///d:/Astra/ml/prioritization/prioritizer.py)
  * [`ml/prioritization/evaluator.py`](file:///d:/Astra/ml/prioritization/evaluator.py)

---

## Workflow J: Selective Regression Engine

* **What it does:** Inspects Git unidiff changes between commits and runs only the specific tests that cover modified code lines and endpoints.
* **Why it exists:** Avoids running the entire 5,000-test suite when a developer only changed a 2-line comment in a utility file.
* **Engine Modules:** `engine/regression/git_diff_parser.py`, `engine/regression/selective_selector.py`, `engine/regression/safety_gate.py`.
* **Safety Gate Rule:** If changes touch core database migrations, shared auth utilities, or package dependencies, the safety gate automatically forces a **full-suite execution** to ensure safety.
* **Files to Inspect:**
  * [`backend/app/api/v1/regression.py`](file:///d:/Astra/backend/app/api/v1/regression.py)
  * [`engine/regression/selective_selector.py`](file:///d:/Astra/engine/regression/selective_selector.py)

---

## Workflow K: Code Studio (Developer Workbench)

* **What it does:** Provides an in-browser development environment where developers can view repository files, make edits, stage commits, inspect git diffs, and execute tests asynchronously.
* **Why it exists:** Lets developers test and edit code directly inside the ASTRA web workspace without switching between external IDEs.
* **API Endpoints:**
  * `GET /api/v1/code-editor/projects/{project_id}/file` (Read file)
  * `POST /api/v1/code-editor/projects/{project_id}/file` (Save file with syntax check)
  * `POST /api/v1/code-editor/projects/{project_id}/execute-test` (Async in-browser test run)
  * `GET /api/v1/code-editor/projects/{project_id}/git/diff` (Inspect working diff)
* **Files to Inspect:**
  * [`backend/app/api/v1/code_editor.py`](file:///d:/Astra/backend/app/api/v1/code_editor.py)
  * [`frontend/src/pages/CodeStudio.tsx`](file:///d:/Astra/frontend/src/pages/CodeStudio.tsx)

---

## Workflow L: CI/CD & GitHub Integration

* **What it does:** Connects ASTRA to GitHub repositories, verifies incoming webhook signatures using HMAC-SHA256, runs automated test pipelines on commit push, and posts rich markdown status comments on Pull Requests.
* **Why it exists:** Embeds ASTRA directly into the developer's everyday Git workflow.
* **API Endpoints:**
  * `POST /api/v1/webhooks/github` (Main GitHub webhook receiver)
  * `POST /api/v1/repair/webhooks/github/pr-merged` (Closed-loop merge listener)
* **Security & Cryptography:** Incoming requests must provide header `X-Hub-Signature-256`. `engine/cicd/hmac_validator.py` computes HMAC-SHA256 of the raw body using `GITHUB_WEBHOOK_SECRET` and performs constant-time string comparison (`hmac.compare_digest`) to prevent timing attacks.
* **Files to Inspect:**
  * [`backend/app/api/v1/webhooks.py`](file:///d:/Astra/backend/app/api/v1/webhooks.py)
  * [`engine/cicd/hmac_validator.py`](file:///d:/Astra/engine/cicd/hmac_validator.py)
  * [`engine/cicd/pr_commenter.py`](file:///d:/Astra/engine/cicd/pr_commenter.py)

---

## Workflow M: Analytics, Telemetry & Quality Reporting

* **What it does:** Aggregates cross-project quality metrics, pass rates, test execution duration trends, Mean Time to Remediation (MTTR), and exports sanitized PDF/HTML executive quality scorecards.
* **Why it exists:** Gives engineering managers and leads visibility into test suite health and defect resolution speed.
* **API Endpoints:**
  * `GET /api/v1/analytics/overview` (High-level dashboard KPIs)
  * `GET /api/v1/analytics/projects/{project_id}/reports` (Project scorecard)
  * `GET /api/v1/analytics/reports/{report_id}/export` (Export PDF/HTML report)
* **Files to Inspect:**
  * [`backend/app/api/v1/analytics.py`](file:///d:/Astra/backend/app/api/v1/analytics.py)
  * [`backend/app/services/analytics_service.py`](file:///d:/Astra/backend/app/services/analytics_service.py)

---

**Next Up:** In [Chapter 6: Database Guide](06-database-guide.md), we will inspect the database models, tables, relationships, and migrations in complete detail!
