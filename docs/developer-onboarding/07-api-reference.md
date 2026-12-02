# 07 — API Reference for Developers

Welcome to Chapter 7! ASTRA exposes a comprehensive RESTful API built with FastAPI under the `/api/v1` prefix. 

This reference documents the API endpoints across all **17 routers**, explaining HTTP methods, status codes, request bodies, permissions, and source files.

---

## 1. HTTP Methods and Status Codes Explained Simply

### HTTP Methods (Verbs)
Think of HTTP methods as verbs describing what you want to do to a resource:

| HTTP Method | Purpose | Real-World Analogy |
|---|---|---|
| **GET** | Read or retrieve data without changing anything. | Looking at a menu in a restaurant. |
| **POST** | Create a new record or trigger an action. | Submitting an order to the kitchen. |
| **PUT** | Replace an entire existing record with a new version. | Replacing your entire contact profile with new information. |
| **PATCH** | Update specific fields of an existing record. | Updating only your phone number on your profile. |
| **DELETE** | Remove a record permanently or soft-delete it. | Throwing an old receipt into the paper shredder. |

### Common HTTP Status Codes
When you make a request, FastAPI responds with a 3-digit status code telling you what happened:

* **`200 OK`**: The request succeeded and data is returned.
* **`201 Created`**: A new resource (user, project, test suite, repair job) was successfully created.
* **`202 Accepted`**: The request was accepted and is running in the background as a Celery task.
* **`400 Bad Request`**: The request was invalid or violated business logic rules.
* **`401 Unauthorized`**: You are not logged in, or your JWT token is missing or expired.
* **`403 Forbidden`**: You are logged in, but your role (e.g. `VIEWER`) does not have permission to do this.
* **`404 Not Found`**: The requested project, defect, or test run does not exist.
* **`422 Unprocessable Entity`**: Pydantic validation failed (e.g. you sent text where a number was required).
* **`429 Too Many Requests`**: Rate limit exceeded (e.g. more than 5 failed logins within 1 minute).
* **`500 Internal Server Error`**: An unhandled crash occurred on the server.

---

## 2. API Versioning & URL Prefix

All active endpoints are grouped under the **`/api/v1`** prefix. This ensures that future breaking changes can be introduced under `/api/v2` without breaking existing clients or integrations.

---

## 3. Categorized Endpoint Reference

### 3.1 Authentication & Profile (`backend/app/api/v1/auth.py`)
Prefix: `/api/v1/auth`

| Method | Path | Purpose | Auth Required | Role | Parameters / Body | Response Summary |
|---|---|---|:---:|:---:|---|---|
| `POST` | `/api/v1/auth/register` | Register new user account | ❌ No | Any | `UserRegisterRequest` (email, password, full_name) | `UserResponse` (`is_approved=False`) |
| `POST` | `/api/v1/auth/login` | Authenticate and obtain JWT | ❌ No | Any | `UserLoginRequest` (email, password) | `TokenResponse` (access_token, token_type) |
| `POST` | `/api/v1/auth/logout` | Invalidate token & clear cookie | ✅ Yes | Any | Bearer Token | `{"message": "Logged out"}` |
| `GET` | `/api/v1/auth/me` | Fetch active user profile | ✅ Yes | Any | Bearer Token | `UserResponse` (id, email, role) |
| `POST` | `/api/v1/auth/first-time-password` | Update default password | ✅ Yes | Any | `NewPasswordRequest` | `{"message": "Password updated"}` |

---

### 3.2 System Administration (`backend/app/api/v1/admin.py`)
Prefix: `/api/v1/admin`

| Method | Path | Purpose | Auth Required | Role | Parameters / Body | Response Summary |
|---|---|---|:---:|:---:|---|---|
| `GET` | `/api/v1/admin/users` | List all users in system | ✅ Yes | `ADMIN` | Query: `limit`, `offset` | List of `UserResponse` objects |
| `GET` | `/api/v1/admin/users/pending` | List users awaiting approval | ✅ Yes | `ADMIN` | Query: `limit`, `offset` | List of unapproved users |
| `POST` | `/api/v1/admin/users/{user_id}/approve` | Approve registered user | ✅ Yes | `ADMIN` | Path: `user_id` | `UserResponse` (`is_approved=True`) |
| `POST` | `/api/v1/admin/users/{user_id}/reject` | Reject & deactivate user | ✅ Yes | `ADMIN` | Path: `user_id` | `UserResponse` (`is_active=False`) |
| `DELETE`| `/api/v1/admin/users/{user_id}` | Soft-delete user | ✅ Yes | `ADMIN` | Path: `user_id` | `{"message": "User deleted"}` |

---

### 3.3 Project Management (`backend/app/api/v1/projects.py`)
Prefix: `/api/v1/projects`

| Method | Path | Purpose | Auth Required | Role | Parameters / Body | Response Summary |
|---|---|---|:---:|:---:|---|---|
| `GET` | `/api/v1/projects` | List projects for user | ✅ Yes | Any | Query: `limit`, `offset` | List of `ProjectResponse` |
| `POST` | `/api/v1/projects` | Create a new project | ✅ Yes | `ADMIN`, `DEV` | `ProjectCreate` (name, repo_url, branch) | `ProjectResponse` (HTTP 201) |
| `GET` | `/api/v1/projects/{project_id}` | Get single project | ✅ Yes | Member | Path: `project_id` | `ProjectDetailResponse` |
| `PUT` | `/api/v1/projects/{project_id}` | Update project metadata | ✅ Yes | `ADMIN`, `DEV` | Path: `project_id`, `ProjectUpdate` | Updated `ProjectResponse` |
| `DELETE`| `/api/v1/projects/{project_id}` | Soft-delete project | ✅ Yes | `ADMIN` | Path: `project_id` | `{"message": "Project deleted"}` |
| `POST` | `/api/v1/projects/{project_id}/members` | Assign member | ✅ Yes | `ADMIN` | `ProjectMemberAdd` (user_id, role) | `ProjectMemberResponse` |

---

### 3.4 Static Code Analysis (`backend/app/api/v1/analyzer.py`)
Prefix: `/api/v1/projects/{project_id}`

| Method | Path | Purpose | Auth Required | Role | Parameters / Body | Response Summary |
|---|---|---|:---:|:---:|---|---|
| `POST` | `/api/v1/projects/{project_id}/analyze` | Trigger AST code analysis | ✅ Yes | `ADMIN`, `DEV` | None (enqueues Celery task) | `HTTP 202 Accepted` (task_id) |
| `GET` | `/api/v1/projects/{project_id}/analysis` | Get latest analysis metrics | ✅ Yes | Member | None | `AnalysisStatusResponse` |
| `GET` | `/api/v1/projects/{project_id}/endpoints` | List discovered endpoints | ✅ Yes | Member | Query: `framework`, `method` | List of `DiscoveredEndpoint` |
| `GET` | `/api/v1/projects/{project_id}/graph` | Fetch Knowledge Graph | ✅ Yes | Member | None | `KnowledgeGraphResponse` (nodes, edges) |

---

### 3.5 Automated Test Generation (`backend/app/api/v1/generator.py`)
Prefix: `/api/v1/generator`

| Method | Path | Purpose | Auth Required | Role | Parameters / Body | Response Summary |
|---|---|---|:---:|:---:|---|---|
| `POST` | `/api/v1/generator/projects/{project_id}/suites` | Generate test suite | ✅ Yes | `ADMIN`, `DEV`, `TESTER` | `TestSuiteGenerateRequest` | `HTTP 202 Accepted` (task_id) |
| `GET` | `/api/v1/generator/projects/{project_id}/suites` | List test suites | ✅ Yes | Member | None | List of `TestSuiteResponse` |
| `GET` | `/api/v1/generator/suites/{suite_id}` | Get single test suite | ✅ Yes | Member | Path: `suite_id` | `TestSuiteDetailResponse` with test cases |

---

### 3.6 Test Execution & Sandbox (`backend/app/api/v1/execution.py`)
Prefix: `/api/v1/execution`

| Method | Path | Purpose | Auth Required | Role | Parameters / Body | Response Summary |
|---|---|---|:---:|:---:|---|---|
| `POST` | `/api/v1/execution/projects/{project_id}/run` | Run test suite in sandbox | ✅ Yes | `ADMIN`, `DEV`, `TESTER` | `ExecutionRunRequest` (suite_id, mode) | `HTTP 202 Accepted` (run_id) |
| `GET` | `/api/v1/execution/runs/{run_id}` | Fetch test run status | ✅ Yes | Member | Path: `run_id` | `TestRunResponse` (passed, failed, duration) |
| `GET` | `/api/v1/execution/runs/{run_id}/results` | Fetch granular results | ✅ Yes | Member | Path: `run_id` | List of `TestResultResponse` with assertions |

---

### 3.7 Defect Triage & Failure Analysis (`backend/app/api/v1/failure_analysis.py`)
Prefix: `/api/v1/failure-analysis`

| Method | Path | Purpose | Auth Required | Role | Parameters / Body | Response Summary |
|---|---|---|:---:|:---:|---|---|
| `GET` | `/api/v1/failure-analysis/projects/{project_id}/defects` | List detected defects | ✅ Yes | Member | Query: `status`, `severity` | List of `FailureAnalysisResponse` |
| `GET` | `/api/v1/failure-analysis/defects/{defect_id}` | Inspect defect root cause | ✅ Yes | Member | Path: `defect_id` | Root-cause details, AST node, stacktrace |
| `POST` | `/api/v1/failure-analysis/defects/{defect_id}/comments` | Add triage comment | ✅ Yes | `ADMIN`, `DEV` | `CommentCreate` (content) | `CommentResponse` |

---

### 3.8 Automated Program Repair (APR) (`backend/app/api/v1/repair.py`)
Prefix: `/api/v1/repair`

| Method | Path | Purpose | Auth Required | Role | Parameters / Body | Response Summary |
|---|---|---|:---:|:---:|---|---|
| `POST` | `/api/v1/repair/defects/{defect_id}/trigger` | Trigger automated repair | ✅ Yes | `ADMIN`, `DEV` | Path: `defect_id` | `RepairJobResponse` (status: `LOCALIZING`) |
| `GET` | `/api/v1/repair/jobs/{job_id}` | Fetch repair job status | ✅ Yes | Member | Path: `job_id` | `RepairJobResponse` with metrics |
| `GET` | `/api/v1/repair/defects/{defect_id}/candidates` | List candidate patches | ✅ Yes | Member | Path: `defect_id` | List of `RepairCandidateResponse` |
| `POST` | `/api/v1/repair/candidates/{candidate_id}/authorize-pr` | Authorize PR creation | ✅ Yes | `ADMIN`, `DEV` (Assigned) | `PRApprovalRequest` (comment) | `PullRequestResponse` (honest 40-char SHA) |
| `POST` | `/api/v1/repair/webhooks/github/pr-merged` | Closed-loop webhook | ❌ (HMAC Signed) | Anyone with HMAC | `X-Hub-Signature-256`, PR payload | `{"status": "closed", "defect_id": ...}` |

---

### 3.9 Machine Learning Test Prioritization (`backend/app/api/v1/ml.py`)
Prefix: `/api/v1/ml`

| Method | Path | Purpose | Auth Required | Role | Parameters / Body | Response Summary |
|---|---|---|:---:|:---:|---|---|
| `POST` | `/api/v1/ml/projects/{project_id}/prioritize` | Predict test run order | ✅ Yes | Member | `PrioritizationRequest` (test_ids) | `PrioritizationResponse` (sorted test IDs) |
| `GET` | `/api/v1/ml/projects/{project_id}/flaky` | List flaky tests in quarantine | ✅ Yes | Member | None | List of flaky tests with Markov states |

---

### 3.10 Selective Regression Testing (`backend/app/api/v1/regression.py`)
Prefix: `/api/v1/regression`

| Method | Path | Purpose | Auth Required | Role | Parameters / Body | Response Summary |
|---|---|---|:---:|:---:|---|---|
| `POST` | `/api/v1/regression/projects/{project_id}/select` | Select tests by git diff | ✅ Yes | Member | `DiffAnalysisRequest` (base_sha, head_sha) | `SelectiveSuiteResponse` (selected tests) |
| `GET` | `/api/v1/regression/projects/{project_id}/impact` | Get change blast radius | ✅ Yes | Member | None | Impacted endpoints and services |

---

### 3.11 Code Studio Developer Workbench (`backend/app/api/v1/code_editor.py`)
Prefix: `/api/v1/code-editor`

| Method | Path | Purpose | Auth Required | Role | Parameters / Body | Response Summary |
|---|---|---|:---:|:---:|---|---|
| `GET` | `/api/v1/code-editor/projects/{project_id}/file` | Read source file | ✅ Yes | Member | Query: `file_path` | File text content with syntax metadata |
| `POST` | `/api/v1/code-editor/projects/{project_id}/file` | Save source file | ✅ Yes | `ADMIN`, `DEV` | `FileSaveRequest` (path, content) | `{"status": "saved"}` (AST checked) |
| `POST` | `/api/v1/code-editor/projects/{project_id}/execute-test` | Run test in browser | ✅ Yes | `ADMIN`, `DEV` | `TestExecutionRequest` | Live execution output & exit code |
| `GET` | `/api/v1/code-editor/projects/{project_id}/git/diff` | Get uncommitted diff | ✅ Yes | Member | None | Working tree git diff string |

---

### 3.12 CI/CD & GitHub Webhooks (`backend/app/api/v1/webhooks.py` & `cicd.py`)
Prefix: `/api/v1/webhooks`

| Method | Path | Purpose | Auth Required | Role | Parameters / Body | Response Summary |
|---|---|---|:---:|:---:|---|---|
| `POST` | `/api/v1/webhooks/github` | Receive GitHub events | ❌ (HMAC Signed) | External | Header: `X-Hub-Signature-256`, push/pr payload | `{"status": "processed"}` |
| `GET` | `/api/v1/cicd/projects/{project_id}/pipelines` | List CI pipeline runs | ✅ Yes | Member | None | List of `CIPipelineResponse` |

---

### 3.13 Quality Analytics & Telemetry (`backend/app/api/v1/analytics.py`)
Prefix: `/api/v1/analytics`

| Method | Path | Purpose | Auth Required | Role | Parameters / Body | Response Summary |
|---|---|---|:---:|:---:|---|---|
| `GET` | `/api/v1/analytics/overview` | Platform quality KPIs | ✅ Yes | Any | None | MTTR, pass rate, total defects |
| `GET` | `/api/v1/analytics/projects/{project_id}/reports` | Project scorecard | ✅ Yes | Member | None | Historical quality metrics |
| `GET` | `/api/v1/analytics/reports/{report_id}/export` | Export PDF/HTML report | ✅ Yes | Member | Query: `format=pdf\|html` | File download stream |

---

## 4. How to Test Endpoints Using `curl`

You can test any endpoint from your terminal using `curl`:

```bash
# 1. Login to get a JWT access token
TOKEN=$(curl -s -X POST http://localhost:8000/api/v1/auth/login \
  -H "Content-Type: application/json" \
  -d '{"email": "dev@astra.local", "password": "DevSecretPassword123!"}' | jq -r .access_token)

# 2. List your projects
curl -X GET http://localhost:8000/api/v1/projects \
  -H "Authorization: Bearer $TOKEN"

# 3. Trigger Automated Program Repair on a defect
curl -X POST http://localhost:8000/api/v1/repair/defects/4b825dc6-42cb-6eb9-a060-e54bf8d69288/trigger \
  -H "Authorization: Bearer $TOKEN"
```

---

**Next Up:** In [Chapter 8: AI and Machine Learning](08-ai-and-machine-learning.md), we explore XGBoost test prioritization and Google Gemini LLM synthesis!
