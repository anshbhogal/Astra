# 06 — Database Guide

Welcome to Chapter 6! In this chapter, we explore how ASTRA stores, structures, and manages its data. 

Whether you are completely new to relational databases or an experienced developer, this guide explains everything from basic database principles to ASTRA's exact SQLAlchemy models and Alembic migrations.

---

## 1. Database Fundamentals for Beginners

Before inspecting ASTRA's tables, let's understand the core concepts of relational databases:

| Concept | What It Means in Simple English | Real-World Analogy |
|---|---|---|
| **Database** | A persistent software system running on a dedicated server that stores and retrieves data reliably. | An entire public library building filled with cataloged book collections. |
| **Table** | A structured collection of data organized into rows and columns. | A single spreadsheet tab (e.g., "Users" or "Projects"). |
| **Row / Record** | A single entry in a table. | One student's row in a school gradebook. |
| **Column / Field** | A specific property stored for every record. | The "Email Address" or "Created Date" column. |
| **Primary Key (PK)** | A unique identifier assigned to every row so no two rows can ever be confused. | A person's Passport Number or Social Security Number. In ASTRA, almost all PKs are `UUID`s (e.g., `4b825dc6-42cb-6eb9-a060-e54bf8d69288`). |
| **Foreign Key (FK)** | A column in one table that references the Primary Key of another table, creating a relationship between them. | A receipt listing a "Customer ID". It connects the receipt to the customer who made the purchase. |
| **Relationship** | A logical connection between tables (One-to-Many, Many-to-Many). | One **Project** can have many **TestSuites**; one **User** can be a member of many **Projects**. |
| **Tenant Isolation** | A security guarantee that data belonging to Company A is completely partitioned and cannot be viewed or modified by Company B. | A bank vault containing separate, lockable safety deposit boxes for each customer. |

---

## 2. Why Does ASTRA Use PostgreSQL?

ASTRA relies on **PostgreSQL 16** for its primary data storage because:
1. **Rock-Solid Reliability (ACID):** Transactions are guaranteed to be Atomic, Consistent, Isolated, and Durable. If your computer reboots halfway through saving a test run, your database won't be corrupted.
2. **Native JSON Support (`JSONB`):** Complex structures like execution telemetry, request snapshots, and AST symbol tables can be stored and queried natively as JSON without sacrificing relational integrity.
3. **High-Performance Composite Indexing:** ASTRA uses composite indexes (indexes spanning multiple columns, like `(project_id, created_at)`) to ensure dashboard queries load in under 10 milliseconds even with 500,000 test results.
4. **Asynchronous Driver Support:** Through `asyncpg` and SQLAlchemy 2.0, FastAPI queries PostgreSQL asynchronously without blocking the web server thread.

---

## 3. Entity-Relationship (ER) Diagram

Below is the entity-relationship map connecting ASTRA's core database models:

```mermaid
erDiagram
    USER ||--o{ PROJECT_MEMBER : "has memberships"
    PROJECT ||--o{ PROJECT_MEMBER : "has members"
    USER ||--o{ PROJECT : "owns"
    PROJECT ||--o{ PROJECT_ANALYSIS : "has analyses"
    PROJECT_ANALYSIS ||--o{ DISCOVERED_ENDPOINT : "discovers"
    PROJECT ||--o{ TEST_SUITE : "contains"
    TEST_SUITE ||--o{ TEST_CASE : "contains"
    PROJECT ||--o{ TEST_RUN : "executes"
    TEST_RUN ||--o{ TEST_RESULT : "records"
    TEST_CASE ||--o{ TEST_RESULT : "evaluates"
    PROJECT ||--o{ G2_DEFECT : "tracks"
    G2_DEFECT ||--o{ G2_REPAIR_JOB : "triggers"
    G2_REPAIR_JOB ||--o{ G2_REPAIR_CANDIDATE : "synthesizes"
    G2_REPAIR_CANDIDATE ||--o{ G2_REPAIR_VERIFICATION : "verifies"
    G2_REPAIR_CANDIDATE ||--o{ G2_REPAIR_PULL_REQUEST : "dispatches"

    USER {
        uuid id PK
        string email UK
        string hashed_password
        string role
        boolean is_approved
        boolean is_active
        integer token_version
    }

    PROJECT {
        uuid id PK
        string name
        string repository_url
        string default_branch
        string language_framework
        uuid owner_id FK
    }

    TEST_SUITE {
        uuid id PK
        uuid project_id FK
        string name
        string target_endpoint
    }

    G2_DEFECT {
        uuid id PK
        uuid project_id FK
        string defect_key UK
        string title
        string severity
        string status
        string fingerprint
    }

    G2_REPAIR_JOB {
        uuid id PK
        uuid defect_id FK
        string status
        string source_commit_sha
    }

    G2_REPAIR_CANDIDATE {
        uuid id PK
        uuid repair_job_id FK
        string generation_method
        string mutator_type
        text patch_diff
        string patch_sha256
        float ranking_score
        string status
    }

    G2_REPAIR_VERIFICATION {
        uuid id PK
        uuid candidate_id FK
        string status
        integer tests_total
        integer tests_passed
        integer tests_failed
    }

    G2_REPAIR_PULL_REQUEST {
        uuid id PK
        uuid candidate_id FK
        string commit_sha
        integer github_pr_number
        string pr_status
    }
```

---

## 4. Canonical Models & Table Reference

ASTRA structures its database across two main model files in `backend/app/models/`:

### A. Core Platform Models (`backend/app/models/domain.py`)

#### 1. `User` (Table: `users`)
* **Purpose:** Stores user authentication identities, credentials, permissions, and session validation metadata.
* **Important Fields:**
  * `id` (`UUID`, PK): Unique user ID.
  * `email` (`String(255)`, Unique, Indexed): User login email.
  * `hashed_password` (`String(255)`): Secure bcrypt hash (never raw text!).
  * `role` (`Enum(UserRole)`): `ADMIN`, `DEVELOPER`, `TESTER`, or `VIEWER`.
  * `is_approved` (`Boolean`): Requires admin approval before allowing login.
  * `token_version` (`Integer`): Incremented on password change to invalidate older JWTs.

#### 2. `Project` (Table: `projects`)
* **Purpose:** Stores connected software repositories.
* **Important Fields:**
  * `id` (`UUID`, PK): Unique project ID.
  * `name` (`String(100)`): Display name (e.g., "Item Service API").
  * `repository_url` (`String(255)`): Git clone URL.
  * `default_branch` (`String(50)`): Default branch (e.g., `main`).
  * `language_framework` (`Enum`): `PYTHON_FASTAPI`, `PYTHON_FLASK`, `NODE_EXPRESS`, etc.
  * `owner_id` (`UUID`, FK): References `users.id`.

#### 3. `ProjectMember` (Table: `project_members`)
* **Purpose:** Maps which users have access to which projects (enforcing multi-tenant isolation).
* **Important Fields:**
  * `project_id` (`UUID`, FK): References `projects.id`.
  * `user_id` (`UUID`, FK): References `users.id`.
  * `role` (`Enum`): Project-specific role override.

#### 4. `ProjectAnalysis` & `DiscoveredEndpoint` (Tables: `project_analyses`, `discovered_endpoints`)
* **Purpose:** Stores static code analysis results and discovered HTTP routes.
* **Important Fields in `discovered_endpoints`:**
  * `path` (`String`): HTTP path (e.g. `/api/v1/items/{id}`).
  * `http_method` (`String`): `GET`, `POST`, `PUT`, `DELETE`.
  * `handler_function` (`String`): Name of Python function handling the route.
  * `file_path` (`String`): Source code file where endpoint is declared.

#### 5. `TestSuite` & `TestCase` (Tables: `test_suites`, `test_cases`)
* **Purpose:** Stores generated test definitions and input parameters.
* **Important Fields in `test_cases`:**
  * `name` (`String`): Test name (e.g., `test_get_item_negative_id`).
  * `input_payload` (`JSON`): Request body parameters and headers.
  * `expected_status` (`Integer`): Expected response status code (e.g., 422).

#### 6. `FailureAnalysisModel` (Table: `failure_analyses`)
* **Purpose:** Stores triage analysis when a test fails.
* **Important Fields:**
  * `category` (`String`): `APPLICATION_BUG`, `INFRASTRUCTURE_ERROR`, `TIMEOUT`.
  * `failing_file` (`String`), `failing_line` (`Integer`), `failing_function` (`String`).
  * `fingerprint` (`String`): Unique hash grouping identical failures together.

---

### B. Enterprise Gen 2 Canonical Models (`backend/app/models/canonical.py`)

#### 1. `G2Defect` (Table: `g2_defects`)
* **Purpose:** The formal, canonical defect entity tracked through the Automated Program Repair lifecycle.
* **Important Fields:**
  * `defect_key` (`String`, Unique): Human-readable defect key (e.g., `DEF-101`).
  * `severity` (`String`): `CRITICAL`, `MAJOR`, `MINOR`.
  * `status` (`String`): `NEW`, `AUTO_REPAIR_PROPOSED`, `AUTO_REPAIR_MERGED`, `CLOSED`.
  * `fingerprint` (`String`): SHA-256 failure signature.

#### 2. `G2RepairJob` (Table: `g2_repair_jobs`)
* **Purpose:** Tracks the lifecycle of an automated repair run.
* **Important Fields:**
  * `defect_id` (`UUID`, FK): References `g2_defects.id`.
  * `status` (`String`): `LOCALIZING`, `SYNTHESIZING`, `COMPLETED`, `FAILED`.
  * `source_commit_sha` (`String(40)`): Git commit SHA on which repair was initiated.
  * `selected_candidate_id` (`UUID`, FK): The winning patch candidate chosen by the regression gate.

#### 3. `G2RepairCandidate` (Table: `g2_repair_candidates`)
* **Purpose:** Stores individual candidate patches generated by mutators or Gemini.
* **Important Fields:**
  * `generation_method` (`String`): `DETERMINISTIC` (rule mutator) or `LLM` (Google Gemini).
  * `mutator_type` (`String`): E.g., `NULL_SAFETY_GUARD_MUTATOR`, `KEY_ERROR_GUARD_MUTATOR`.
  * `patch_diff` (`Text`): Unified diff format (`--- a/file.py\n+++ b/file.py...`).
  * `patch_sha256` (`String(64)`): Cryptographic hash of the patch diff.
  * `ranking_score` (`Float`): Score computed by the Zero-Observed-Regression Gate ($0.0 \dots 1.0$).
  * `status` (`String`): `VERIFIED` (passed gate) or `REJECTED` (failed regression).

#### 4. `G2RepairVerification` (Table: `g2_repair_verifications`)
* **Purpose:** Mathematical proof record verifying that a candidate patch passed all regression tests.
* **Important Fields:**
  * `candidate_id` (`UUID`, FK): References `g2_repair_candidates.id`.
  * `status` (`String`): `PASSED` or `FAILED`.
  * `tests_total`, `tests_passed`, `tests_failed`, `tests_error`, `tests_timeout` (`Integer`): Exact test execution counts.

#### 5. `G2RepairPullRequest` (Table: `g2_repair_pull_requests`)
* **Purpose:** Tracks the external GitHub Pull Request created upon human authorization.
* **Important Fields:**
  * `commit_sha` (`String(40)`): Honest 40-character Git commit SHA.
  * `github_pr_number` (`Integer`): GitHub PR number (e.g., `#42`).
  * `pr_status` (`String`): `OPEN`, `MERGED`, `CLOSED`.

---

## 5. How Database Migrations Work (Alembic)

In production software, you cannot just delete the database and start over when you add a new column. You use **Alembic migrations** to evolve the database safely.

Here is how Alembic works in ASTRA:
1. **Migration Scripts:** Located in [`backend/app/db/migrations/versions/`](file:///d:/Astra/backend/app/db/migrations/).
2. **Environment Configuration:** [`backend/app/db/migrations/env.py`](file:///d:/Astra/backend/app/db/migrations/env.py) imports `Base.metadata` from `domain.py` and `canonical.py`.
3. **Applying Migrations:** When the backend container starts, it runs:
   ```bash
   alembic upgrade head
   ```
   This executes all pending migration scripts sequentially, bringing PostgreSQL up to date with the latest code models without deleting existing data.

---

## 6. How to Trace a Database Operation From Code

Suppose a developer wants to understand where project data is saved when an API call arrives:

```text
Step 1: The API Route
  └─ File: backend/app/api/v1/projects.py
     Function: create_project(payload: ProjectCreate, db: AsyncSession = Depends(get_db))
     Action: Receives validated Pydantic payload, calls ProjectService.

Step 2: The Service Layer
  └─ File: backend/app/services/project_service.py
     Function: ProjectService.create_project(db: AsyncSession, data: ProjectCreate, owner: User)
     Action: Instantiates the SQLAlchemy model:
             project = Project(name=data.name, repository_url=data.repository_url, owner_id=owner.id)
             db.add(project)
             await db.commit()
             await db.refresh(project)

Step 3: The ORM Model
  └─ File: backend/app/models/domain.py
     Class: Project(Base)
     Table: "projects"
     Action: Translates Python attributes to PostgreSQL columns.

Step 4: The Database Session
  └─ File: backend/app/db/session.py
     Object: AsyncSession connected via postgresql+asyncpg://...
     Action: Executes async INSERT statement into PostgreSQL port 5432.
```

---

**Next Up:** In [Chapter 7: API Reference](07-api-reference.md), we document all 92 REST API endpoints across all 17 routers!
