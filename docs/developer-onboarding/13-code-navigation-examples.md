# 13 — Code Navigation Examples

Welcome to Chapter 13! The best way to learn a large codebase is to trace real requests from the moment they enter the system to the moment data is saved in the database or returned to the user.

Below are **10 step-by-step code-tracing walkthroughs** using actual file paths, class names, and function signatures.

---

## Example 1: Tracing the User Login Request

**Question:** *When a user enters their email and password and clicks "Login", which files execute?*

```text
Step 1: Frontend Form Submission
  └─ File: frontend/src/pages/Login.tsx
     Function: handleLogin(e: React.FormEvent)
     Action: Collects email and password, calls authService.login(email, password).

Step 2: Axios HTTP Client
  └─ File: frontend/src/services/api.ts
     Function: api.post("/auth/login", { email, password })
     Action: Sends HTTP POST JSON payload to backend port 8000.

Step 3: FastAPI Route Handler
  └─ File: backend/app/api/v1/auth.py
     Function: @router.post("/login", response_model=TokenResponse)
               async def login(payload: UserLoginRequest, db: AsyncSession = Depends(get_db))
     Action: Validates payload with Pydantic, calls AuthService.authenticate_user.

Step 4: Authentication Service
  └─ File: backend/app/services/auth_service.py
     Function: AuthService.authenticate_user(db, email, password)
     Action: Queries User model where User.email == email.
             Calls verify_password(password, user.hashed_password) in core/security.py.
             Verifies user.is_active and user.is_approved.

Step 5: JWT Generation
  └─ File: backend/app/core/security.py
     Function: create_access_token(subject=user.id, role=user.role, token_version=user.token_version)
     Action: Encodes JWT with 15-minute expiration using settings.JWT_SECRET.

Step 6: Response & State Store
  └─ File: frontend/src/store/authStore.ts
     Function: setAuth(token, user)
     Action: Stores token in memory, sets React user state, redirects to /dashboard.
```

---

## Example 2: Finding Where Role Permissions Are Checked

**Question:** *How does ASTRA prevent a `VIEWER` from creating a project?*

```text
Step 1: Route Declaration with Dependency Injection
  └─ File: backend/app/api/v1/projects.py
     Function: @router.post("", response_model=ProjectResponse, status_code=201)
               async def create_project(..., current_user: User = Depends(get_current_user))
     Action: FastAPI automatically calls get_current_user before executing the function.

Step 2: JWT Decoding and User Resolution
  └─ File: backend/app/core/security.py
     Function: get_current_user(token: str = Depends(oauth2_scheme), db: AsyncSession = Depends(get_db))
     Action: Decodes token. If signature is valid, queries database for User by ID.
             Returns current_user object with role attribute (e.g. UserRole.VIEWER).

Step 3: Role Enforcement Guard
  └─ File: backend/app/api/v1/projects.py (lines 45-50)
     Code:
     if current_user.role not in [UserRole.ADMIN, UserRole.DEVELOPER]:
         raise HTTPException(
             status_code=status.HTTP_403_FORBIDDEN,
             detail="Only Administrators and Developers can create projects."
         )
     Action: If current_user.role == UserRole.VIEWER, execution immediately aborts
             and returns HTTP 403 Forbidden.
```

---

## Example 3: Tracing Project Creation

**Question:** *When an Admin creates a new project, how does it get saved to PostgreSQL?*

```text
Step 1: HTTP POST Route
  └─ File: backend/app/api/v1/projects.py
     Function: create_project(data: ProjectCreate, db: AsyncSession, current_user: User)
     Action: Passes validated data to ProjectService.create_project.

Step 2: Business Logic & Tenancy Assignment
  └─ File: backend/app/services/project_service.py
     Function: ProjectService.create_project(db, data, owner)
     Action:
     1. Creates Project instance:
        project = Project(
            name=data.name,
            repository_url=data.repository_url,
            default_branch=data.default_branch or "main",
            language_framework=data.language_framework,
            owner_id=owner.id
        )
        db.add(project)
        await db.flush()
     2. Assigns owner as project member:
        member = ProjectMember(project_id=project.id, user_id=owner.id, role=owner.role)
        db.add(member)
     3. Commits transaction:
        await db.commit()
        await db.refresh(project)
     4. Returns project object serialized via ProjectResponse.
```

---

## Example 4: Following Static Repository Analysis

**Question:** *How does ASTRA parse a repository and extract all HTTP routes?*

```text
Step 1: Trigger API Endpoint
  └─ File: backend/app/api/v1/analyzer.py
     Function: @router.post("/projects/{project_id}/analyze")
     Action: Updates ProjectAnalysis status to "PENDING", enqueues Celery task:
             analyze_repository_task.delay(project_id)
             Returns HTTP 202 Accepted.

Step 2: Celery Background Task
  └─ File: backend/app/tasks/analyzer_tasks.py
     Function: @celery_app.task
               def analyze_repository_task(project_id):
     Action: Connects to DB, updates status to "RUNNING", calls AnalyzerService.

Step 3: Analyzer Service
  └─ File: backend/app/services/analyzer_service.py
     Function: AnalyzerService.run_analysis(project_id)
     Action: Clones repo or reads project path, calls PythonASTParser.

Step 4: Abstract Syntax Tree Extraction
  └─ File: engine/analyzer/parsers/python_ast.py
     Function: PythonASTParser.parse_file(file_path, content)
     Action: Calls ast.parse(content).
             Iterates over ast.FunctionDef nodes looking for route decorators
             (e.g., @app.get, @router.post).
             Extracts path, method, docstring, and parameters.

Step 5: Database Persistence
  └─ File: backend/app/services/analyzer_service.py
     Action: Inserts DiscoveredEndpoint rows into PostgreSQL.
             Updates ProjectAnalysis status to "COMPLETED".
```

---

## Example 5: Tracing Automated Test Generation

**Question:** *How does ASTRA generate boundary test cases for an endpoint?*

```text
Step 1: Test Generation Request
  └─ File: backend/app/api/v1/generator.py
     Function: @router.post("/projects/{project_id}/suites")
     Action: Receives TestSuiteGenerateRequest, enqueues generation_tasks.generate_suite_task.

Step 2: Generation Engine
  └─ File: engine/generator/suite_generator.py
     Function: TestSuiteGenerator.generate_suite(endpoint_spec)
     Action: Calls data generators in engine/generator/data_generators/:
             - numeric.py: Generates 0, -1, max_int, overflow floats.
             - string.py: Generates empty string, 10,000 char string, SQL injection probes.
             - collections.py: Generates empty list, null items.

Step 3: Synthesis of Executable pytest File
  └─ File: engine/generator/unit_test_synthesizer.py
     Function: UnitTestSynthesizer.synthesize(test_cases)
     Action: Generates executable Python test functions using AST templates.

Step 4: Persistence
  └─ File: backend/app/models/domain.py
     Action: Saves TestSuite and TestCase records to PostgreSQL.
```

---

## Example 6: Following Test Execution in the Sandbox

**Question:** *How does a test get sent to the isolated sandbox runner and executed?*

```text
Step 1: Trigger Test Run
  └─ File: backend/app/api/v1/execution.py
     Function: @router.post("/projects/{project_id}/run")
     Action: Enqueues execution_tasks.run_test_suite_task.

Step 2: Sandbox Client Invocation
  └─ File: engine/execution/sandbox_client.py
     Function: SandboxClient.execute(command, timeout_seconds=30)
     Action: Sends HTTP POST to http://sandbox_runner:8001/execute
             Headers: {"X-Sandbox-Token": SERVICE_TOKEN}.

Step 3: Sandbox Runner Daemon
  └─ File: sandbox_runner/main.py
     Function: @app.post("/execute") def execute_sandbox(payload)
     Action: Calls docker.from_env().containers.create(
                 image="python:3.11-slim",
                 command=payload.command,
                 network_mode="none",
                 mem_limit="512m",
                 pids_limit=128,
                 user="10001:10001",
                 read_only=True
             ).
             Starts container, awaits exit, captures stdout/stderr, terminates container.

Step 4: Result Parsing & Storage
  └─ File: backend/app/services/execution_service.py
     Action: Evaluates exit_code (0 = Passed, non-zero = Failed).
             Saves TestRun and TestResult records in PostgreSQL.
```

---

## Example 7: Understanding Defect Creation

**Question:** *When a test crashes with an unhandled exception, how does it become a Defect?*

```text
Step 1: Test Failure Capture
  └─ File: backend/app/services/execution_service.py
     Action: If test_result.outcome == TestOutcome.FAILED, calls FailureAnalysisService.

Step 2: Stacktrace Fingerprinting
  └─ File: engine/triage/defect_clustering.py
     Function: compute_failure_fingerprint(stacktrace, error_message)
     Action: Normalizes memory addresses (0x7fff...) and computes canonical SHA-256 hash.

Step 3: Root Cause Statement Pinpointing
  └─ File: engine/repair/ast_pinpointer.py
     Function: ASTPinpointer.pinpoint_fault(source_code, failing_line)
     Action: Traverses AST to find the exact statement node (Attribute, BinOp, Subscript).

Step 4: Defect Persistence
  └─ File: backend/app/models/canonical.py
     Action: Inserts G2Defect record with status="NEW", defect_key="DEF-101",
             storing fault location, exception type, and fingerprint.
```

---

## Example 8: Tracing XGBoost Test Prioritization

**Question:** *How does ASTRA reorder tests using the trained machine learning model?*

```text
Step 1: Prioritization API Call
  └─ File: backend/app/api/v1/ml.py
     Function: @router.post("/projects/{project_id}/prioritize")
     Action: Calls MLService.prioritize_tests(project_id, test_ids).

Step 2: Feature Matrix Construction
  └─ File: ml/dataset/builder.py
     Function: extract_features_for_tests(test_ids, project_history)
     Action: Computes the 7 numerical features:
             [historical_failure_rate, recent_failure_rate_5runs, transition_entropy,
              avg_latency, latency_std, category_severity_weight, code_churn_score].

Step 3: XGBoost Model Loading & Prediction
  └─ File: ml/prioritization/prioritizer.py
     Function: TestPrioritizer.predict_priority(test_features)
     Action: Loads joblib model artifact from ml/models/.
             Executes model.predict_proba(features)[:, 1] to calculate failure likelihoods.
             Sorts test IDs descending by predicted probability.
             Returns reordered test list.
```

---

## Example 9: Tracing an Automated Program Repair Request

**Question:** *What happens when a developer clicks "Trigger Auto-Repair" on a defect?*

```text
Step 1: Trigger APR Endpoint
  └─ File: backend/app/api/v1/repair.py
     Function: @router.post("/defects/{defect_id}/trigger", status_code=201)
     Action: Validates user is ADMIN or DEVELOPER assigned to the project.
             Fetches defect from database.

Step 2: Repair Eligibility Evaluation
  └─ File: engine/repair/eligibility_policy.py
     Function: RepairEligibilityPolicy.evaluate(severity, file_path, exception_type)
     Action: Rejects critical auth files or security-sensitive paths.
             If eligible, creates G2RepairJob with status="LOCALIZING".

Step 3: Deterministic Mutator Selection
  └─ File: engine/repair/service.py
     Function: RepairJobService.execute_repair(...)
     Action: Matches exception_type:
             - If AttributeError: Calls NullSafetyGuardMutator.
             - If KeyError: Calls KeyErrorGuardMutator.
             - If ZeroDivisionError: Calls NullSafetyGuardMutator (division guard).
             Generates candidate unified diff patch.

Step 4: Patch Validation
  └─ File: engine/repair/patch_validator.py
     Function: PatchValidator.validate(original_code, diff_text)
     Action: Checks AST syntax, ensures patch is within function scope,
             and verifies no test files were deleted.

Step 5: Zero-Observed-Regression Gate
  └─ File: engine/repair/regression_gate.py
     Function: ZeroObservedRegressionGate.verify_candidate(...)
     Action: Runs defect test and regression tests in ephemeral sandbox.
             Computes ranking_score: 0.35(Adequacy) + 0.35(Safety) + 0.15(Confidence) ...
             If all regression tests pass: sets status="VERIFIED".

Step 6: Candidate Persistence
  └─ File: backend/app/api/v1/repair.py
     Action: Saves G2RepairCandidate and G2RepairVerification in PostgreSQL.
             Updates G2RepairJob status to "COMPLETED".
```

---

## Example 10: Tracing a Closed-Loop GitHub Webhook

**Question:** *When an engineer merges an ASTRA Pull Request on GitHub, how does the defect close?*

```text
Step 1: GitHub Sends Webhook
  └─ Action: GitHub issues POST /api/v1/repair/webhooks/github/pr-merged
             Header: X-Hub-Signature-256: sha256=d5b8...
             Body: {"pull_request": {"number": 42, "merged": true}}

Step 2: Cryptographic Signature Validation
  └─ File: engine/cicd/hmac_validator.py
     Function: HMACValidator.verify_signature(raw_body, signature, secret)
     Action: Computes hmac.new(secret, raw_body, sha256).hexdigest().
             Compares with X-Hub-Signature-256 using constant-time hmac.compare_digest.
             If forged or invalid, returns HTTP 401.

Step 3: PR Record Correlation
  └─ File: backend/app/api/v1/repair.py
     Function: @router.post("/webhooks/github/pr-merged")
     Action: Queries G2RepairPullRequest where github_pr_number == 42.

Step 4: Defect Closure
  └─ File: backend/app/api/v1/repair.py
     Action: Updates G2RepairPullRequest status to "MERGED".
             Updates corresponding G2Defect status to "CLOSED".
             Commits transaction to PostgreSQL.
             Returns {"status": "closed", "defect_id": ...}.
```

---

**Next Up:** In [Chapter 14: Beginner Learning Roadmap](14-beginner-learning-roadmap.md), we lay out a 10-stage curriculum for your first month on the project!
