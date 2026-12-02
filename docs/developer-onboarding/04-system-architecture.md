# 04 — System Architecture

Welcome to Chapter 4! In this chapter, we explore how ASTRA is architected as a distributed system. We use simple diagrams and step-by-step walkthroughs to explain how data flows across web servers, background workers, databases, sandboxes, and AI models.

---

## 1. High-Level System Architecture

ASTRA is built as a set of decoupled, containerized services managed by Docker Compose. Here is the big picture:

```mermaid
graph TB
    subgraph Client ["Client Layer"]
        Browser["Web Browser (React SPA)"]
        GitHub["GitHub Webhooks / CI"]
    end

    subgraph WebServer ["Web & API Layer (Port 8000)"]
        FastAPI["FastAPI Web Server<br>(backend/app)"]
        AuthMiddleware["JWT & RBAC Middleware"]
    end

    subgraph MessageQueue ["Async Queue (Port 6379)"]
        Redis[("Redis Message Broker & Cache")]
    end

    subgraph Workers ["Distributed Worker Layer"]
        CeleryWorker["Celery Background Worker<br>(astra_celery)"]
    end

    subgraph Storage ["Database Layer (Port 5433)"]
        Postgres[("PostgreSQL 16 Database<br>(astra_postgres)")]
    end

    subgraph Sandbox ["Isolated Execution Layer (Port 8001)"]
        SandboxRunner["Sandbox Runner Service<br>(astra_sandbox_runner)"]
        DockerContainers["Ephemeral Docker Containers"]
    end

    subgraph Intelligence ["AI & External Services"]
        XGBoost["XGBoost ML Prioritizer<br>(ml/prioritization)"]
        Gemini["Google Gemini LLM API<br>(generativelanguage.googleapis.com)"]
    end

    Browser -- "HTTP REST (Port 3000 -> 8000)" --> FastAPI
    GitHub -- "Signed Webhook POST" --> FastAPI
    FastAPI --> AuthMiddleware
    AuthMiddleware --> Postgres
    FastAPI -- "Enqueue Tasks" --> Redis
    Redis --> CeleryWorker
    CeleryWorker --> Postgres
    CeleryWorker --> XGBoost
    CeleryWorker -- "HTTP POST" --> SandboxRunner
    SandboxRunner --> DockerContainers
    CeleryWorker -- "x-goog-api-key Header" --> Gemini
```

### Step-by-Step Architecture Walkthrough
1. **The Client Layer:** Users interact with ASTRA through the React Single-Page Application (SPA) on port 3000. GitHub also talks to this layer by sending webhook events when developers push commits or merge pull requests.
2. **The Web & API Layer:** The FastAPI server (port 8000) acts as the front door. Every request passes through authentication and authorization middleware to verify JWT tokens and user roles.
3. **The Database Layer:** PostgreSQL holds all persistent data (users, projects, test runs, defects, and repair candidates).
4. **The Asynchronous Queue:** When an operation takes more than a fraction of a second (like running 50 tests or analyzing an entire git repository), FastAPI publishes a task to Redis.
5. **The Distributed Workers:** A dedicated Celery worker pulls jobs from Redis, executes the heavy computational engine, queries ML models, and saves results back to PostgreSQL.
6. **The Sandbox Layer:** Untrusted code execution is delegated to the `sandbox_runner` daemon, which creates ephemeral containers with strict resource limits and network isolation.
7. **The AI Layer:** Offline XGBoost models rank test priorities, while the Google Gemini API is called for semantic code synthesis when needed.

---

## 2. Frontend-to-Backend Request Flow

How does a user click turn into data on screen? Let's follow a developer viewing project details:

```mermaid
sequenceDiagram
    autonumber
    actor Dev as Developer
    participant UI as React Frontend (ProjectDetail.tsx)
    participant APIClient as Axios Client (services/api.ts)
    participant FastAPI as FastAPI Router (api/v1/projects.py)
    participant Security as Auth & RBAC (core/rbac.py)
    participant DB as PostgreSQL (AsyncSession)

    Dev->>UI: Clicks "View Project Alpha"
    UI->>APIClient: getProject(projectId)
    Note over APIClient: Injects "Authorization: Bearer <JWT>"
    APIClient->>FastAPI: GET /api/v1/projects/{projectId}
    FastAPI->>Security: get_current_user() & verify_role()
    Security-->>FastAPI: User authorized (Role: DEVELOPER)
    FastAPI->>DB: execute(select(Project).where(id == projectId))
    DB-->>FastAPI: Project record with endpoints & runs
    FastAPI-->>APIClient: HTTP 200 OK (JSON ProjectResponse)
    APIClient-->>UI: Deserialized Project Object
    UI-->>Dev: Displays Project Details, Endpoints, and Stats
```

### Explanation of the Request Flow
1. **Action:** The developer clicks on a project card.
2. **Token Injection:** The frontend Axios HTTP client intercepts the outgoing request and attaches the developer's JWT token to the `Authorization: Bearer <token>` header.
3. **Routing:** FastAPI routes the request to `get_project()` in `backend/app/api/v1/projects.py`.
4. **Security Enforcement:** FastAPI's dependency injection (`Depends(get_current_user)`) decodes the JWT, validates that the user's session is active, and verifies that the user is an assigned member of this specific project (multi-tenant isolation).
5. **Database Query:** Using an asynchronous SQLAlchemy session, FastAPI queries the `projects` table.
6. **Response:** FastAPI serializes the database model into a clean JSON Pydantic response schema (`ProjectResponse`) and returns HTTP 200 OK.
7. **Rendering:** React updates its component state and renders the project details instantly.

---

## 3. Backend Internal Layering (Clean Architecture)

ASTRA follows a strict **Layered Architecture** inside `backend/app/` to prevent messy, tangled code:

```mermaid
graph TD
    subgraph PresentationLayer ["1. Presentation Layer (api/v1/)"]
        Router["FastAPI Routers<br>• Validates HTTP requests<br>• Checks RBAC permissions<br>• Returns HTTP status codes"]
    end

    subgraph ValidationLayer ["2. Validation Layer (schemas/)"]
        Schemas["Pydantic Schemas<br>• Request validation models<br>• Response serialization models"]
    end

    subgraph ServiceLayer ["3. Business Service Layer (services/)"]
        Services["Domain Services<br>• ProjectService, AnalysisService<br>• Multi-step business workflows"]
    end

    subgraph EngineLayer ["4. Autonomous Engine Layer (engine/)"]
        Engine["Engine Modules<br>• AST Pinpointer, Mutators<br>• Regression Gate, PatchValidator"]
    end

    subgraph PersistenceLayer ["5. Persistence Layer (models/ & db/)"]
        Models["SQLAlchemy ORM Models<br>• domain.py & canonical.py<br>• AsyncSession & PostgreSQL"]
    end

    Router --> Schemas
    Router --> Services
    Services --> Engine
    Services --> Models
    Engine --> Models
```

### The Separation of Concerns
* **Routers never write raw SQL:** Routers only handle HTTP-specific tasks (status codes, headers, query parameters).
* **Schemas protect the models:** External users send JSON matching Pydantic schemas; they never interact with database entities directly.
* **Services contain the business rules:** If project creation requires creating an audit log and triggering an initial analysis, that coordination happens in `project_service.py`.
* **The Engine remains pure:** Core static analysis and patch algorithms do not depend on FastAPI; they take pure Python strings or AST nodes and return pure results.

---

## 4. Background Task Execution Flow (Celery + Redis)

Heavy jobs cannot run inside the web server's HTTP loop, or the browser would time out after 30 seconds. Here is how ASTRA executes background jobs asynchronously:

```mermaid
sequenceDiagram
    autonumber
    actor User as User
    participant Router as API Router (api/v1/analyzer.py)
    participant Redis as Redis Queue (redis:6379)
    participant Worker as Celery Worker (tasks/analyzer_tasks.py)
    participant Engine as Engine (analyzer/parsers/python_ast.py)
    participant DB as PostgreSQL

    User->>Router: POST /api/v1/projects/{id}/analyze
    Router->>DB: Set project_analysis.status = "PENDING"
    Router->>Redis: enqueue("run_repository_analysis", projectId)
    Router-->>User: HTTP 202 Accepted (job_id: "task-1234")

    Note over User,Router: HTTP request finishes in 25ms! User is not blocked.

    Redis->>Worker: Worker picks up task from queue
    Worker->>DB: Set project_analysis.status = "RUNNING"
    Worker->>Engine: Parse AST, extract routes & functions
    Engine-->>Worker: Discovered 24 endpoints, 45 functions
    Worker->>DB: Insert DiscoveredEndpoint records
    Worker->>DB: Set project_analysis.status = "COMPLETED"
```

### Plain English Explanation
1. When the user requests a code analysis, the API router records a new pending status in PostgreSQL and pushes a message to Redis.
2. The router immediately responds to the user with `HTTP 202 Accepted` and a job ID in under 30 milliseconds.
3. The user's browser polls `GET /api/v1/tasks/{job_id}` or listens for updates.
4. Meanwhile, a completely separate process—the Celery worker—picks up the task from Redis, reads the repository files, parses the AST, and saves the discovered endpoints into the database.
5. When the worker finishes, it updates the database status to `COMPLETED`. The next time the user's browser checks, it displays the completed results!

---

## 5. AI and Machine Learning Integration Flow

ASTRA uses a **deterministic-first, multi-tier intelligence pipeline**:

```mermaid
flowchart TD
    A["Test Failure Detected<br>(e.g. AttributeError)"] --> B["AST Pinpointer identifies faulty line & node"]
    B --> C{"Can a Deterministic Mutator fix it?"}
    
    C -- "YES (Null Guard, Key Error, Boundary)" --> D["Generate Deterministic Patch<br>(e.g. NullSafetyGuardMutator)"]
    C -- "NO (Complex logic bug)" --> E{"Is Google Gemini Configured?"}
    
    E -- "YES (GEMINI_API_KEY present)" --> F["Call GeminiProvider.generate_structured()<br>Transmit via x-goog-api-key header"]
    E -- "NO (Offline mode)" --> G["Report REPAIR_FAILED honestly<br>Zero Mock Fabrication!"]
    
    F --> H["Strip markdown fences & parse JSON diff"]
    D --> I["PatchValidator: Check AST Syntax & Scope"]
    H --> I
    
    I --> J["ZeroObservedRegressionGate: Run Sandbox Tests"]
    J --> K{"Did patch pass without regressions?"}
    
    K -- "YES" --> L["Persist Candidate (status: VERIFIED)<br>Generate 40-char Git Commit SHA"]
    K -- "NO" --> M["Reject Candidate (status: REJECTED)"]
    
    L --> N["Human Review & PR Dispatch"]
```

### Plain English Explanation
* **Tier 1 (Deterministic First):** When a bug occurs, ASTRA first tests if an exact mathematical rule mutator can fix it. For example, dereferencing `None` or dividing by zero doesn't require an LLM; it can be fixed with 100% certainty by adding a guard statement in 2 milliseconds.
* **Tier 2 (Gemini LLM for Complex Logic):** If deterministic mutators cannot patch the fault, ASTRA calls the Google Gemini API. It sends the fault location, source snippet, and failure traceback, asking for a structured JSON patch.
* **Tier 3 (Honest Offline Fallback):** If Gemini is not configured, ASTRA does not invent fake candidate patches or pretend tests passed; it honestly reports that repair failed.
* **Tier 4 (Mathematical Gate):** Every patch (whether from a rule or Gemini) must pass the `ZeroObservedRegressionGate` in an isolated sandbox before any human ever sees it.

---

## 6. GitHub CI/CD Closed-Loop Integration Flow

ASTRA integrates with GitHub via cryptographically verified webhooks to create a complete closed loop:

```mermaid
sequenceDiagram
    autonumber
    participant Dev as Human Developer / Tech Lead
    participant ASTRA as ASTRA UI & API
    participant Engine as AutonomousPRDispatcher
    participant GitHub as GitHub Repository (Remote)

    Dev->>ASTRA: Reviews Verified Candidate Diff & clicks "Authorize PR"
    ASTRA->>Engine: dispatch_pull_request(candidate_id)
    Engine->>Engine: Create local git branch "astra/fix-DEF-101"
    Engine->>Engine: Commit verified patch with honest 40-char SHA
    Engine->>GitHub: Push branch & Open PR via GitHub API
    GitHub-->>Dev: GitHub PR #42 ready for code review!

    Note over Dev,GitHub: Developer reviews and clicks "Merge Pull Request" on GitHub

    GitHub->>ASTRA: POST /api/v1/repair/webhooks/github/pr-merged
    Note over ASTRA: Validates HMAC-SHA256 signature (X-Hub-Signature-256)
    Note over ASTRA: Verifies replay protection (nonce / PR state)
    ASTRA->>ASTRA: Updates canonical G2Defect status to CLOSED
    ASTRA-->>GitHub: HTTP 200 OK (Defect DEF-101 closed)
```

### Plain English Explanation
1. **Approval:** A human reviewer inspects the automated patch and clicks **Authorize PR** in the ASTRA interface.
2. **Branch & Commit:** ASTRA generates a deterministic branch name (`astra/fix-DEF-101-<hash>`), creates a genuine Git commit with audit metadata, and opens a Pull Request on GitHub.
3. **Merge Event:** When the engineering team merges the PR on GitHub, GitHub automatically sends a webhook POST request back to ASTRA.
4. **HMAC Cryptography:** ASTRA validates the `X-Hub-Signature-256` header using its secret key (`GITHUB_WEBHOOK_SECRET`) to ensure the request genuinely came from GitHub and was not forged.
5. **Closure:** ASTRA marks the defect as resolved and closed in its database. The loop is complete!

---

**Next Up:** In [Chapter 5: Complete Workflows](05-complete-workflows.md), we will inspect all 13 individual operational workflows in forensic detail!
