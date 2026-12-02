# 15 — Technical Glossary

Welcome to Chapter 15! In this chapter, we provide simple, beginner-friendly definitions of the 45+ technical terms used throughout ASTRA's codebase, documentation, and architecture.

---

### A
* **Abstract Syntax Tree (AST):** A tree representation of source code created by a compiler or parser. Instead of treating code as plain text, an AST represents code as structured objects (e.g. `FunctionDef`, `If`, `Assign`, `Return`), allowing ASTRA to inspect and transform code without executing it.
* **Alembic:** A database migration tool for Python that works with SQLAlchemy to evolve PostgreSQL table structures over time without deleting data.
* **APFD (Average Percentage of Faults Detected):** A mathematical metric ($0.0 \dots 1.0$) used to evaluate how quickly a prioritized test queue detects all known bugs. Higher scores mean bugs are caught earlier.
* **API (Application Programming Interface):** A standardized set of rules and protocols that lets two software applications communicate over a network.
* **Async / Await:** Python syntax for asynchronous programming. It allows a web server to handle thousands of requests concurrently by pausing a function while waiting for I/O (like a database query) and resuming it when data is ready.
* **Authentication (AuthN):** The process of verifying *who you are* (e.g., verifying an email and password or checking a JWT signature).
* **Authorization (AuthZ):** The process of verifying *what you are allowed to do* (e.g., verifying that a user has the `DEVELOPER` role and is assigned to Project A).

### B
* **Backend:** The server-side portion of ASTRA (built with Python FastAPI and PostgreSQL) that processes logic, queries databases, and runs background jobs.
* **Background Worker:** A separate operating system process (like Celery) that executes long, CPU-heavy tasks in the background without freezing the web server.
* **Bcrypt:** A secure, one-way password hashing algorithm designed to protect passwords against brute-force attacks by using a computational work factor (salt + rounds).
* **Boundary Value Analysis:** A software testing technique that tests inputs at the extreme edges of valid and invalid ranges (e.g. testing `0`, `-1`, `max_int`, or empty strings).

### C
* **Celery:** A distributed task queue system for Python that passes background jobs from FastAPI to workers using Redis as a message broker.
* **CI/CD (Continuous Integration / Continuous Deployment):** An automated software engineering practice where code changes are automatically tested, built, and deployed upon every Git push.
* **Code Churn:** A metric measuring how many lines of code were added, modified, or deleted in a file between Git commits.
* **Combinatorial Testing:** A testing approach that tests permutations of parameters (e.g., pairwise all-pairs testing) to maximize coverage while minimizing test counts.
* **Commit SHA:** A 40-character cryptographic hexadecimal string (like `4b825dc642cb6eb9a060e54bf8d69288fbee4904`) that uniquely identifies a specific snapshot in Git history.
* **Container:** A lightweight, standalone package containing software and all its dependencies so it runs identically on any machine (powered by Docker).

### D
* **Database:** An organized, permanent data storage system (in ASTRA, PostgreSQL 16) that persists data safely across reboots.
* **Defect:** A formal record in ASTRA representing a reproducible test failure or application crash that requires human or automated remediation.
* **Dependency Graph / Knowledge Graph:** A directed graph data structure showing which modules, functions, and database models depend on each other.
* **Deterministic:** A system or algorithm that produces the exact same output every single time given the same input, with zero randomness or hallucinations.
* **Docker Image:** A read-only template with instructions for creating a Docker container.

### E
* **Endpoint:** A specific URL path exposed by an API (like `POST /api/v1/projects`) where requests can be sent to perform actions or fetch data.
* **Entity-Relationship (ER) Diagram:** A visual diagram showing database tables and how foreign keys connect them.

### F
* **FastAPI:** A modern, high-performance web framework for Python based on standard type hints and `async`/`await`.
* **Feature (Machine Learning):** An individual measurable property or variable of an item being analyzed (e.g., `code_churn_score`, `historical_failure_rate`).
* **Fixture (pytest):** A reusable setup function in pytest (like `db_session` or `client` in `conftest.py`) that prepares test data or database connections before a test runs and tears them down afterward.
* **Flaky Test:** A test that exhibits nondeterministic behavior—sometimes passing and sometimes failing on identical code without changes.
* **Foreign Key (FK):** A column in a relational database table that points to the primary key of another table to establish a relationship.
* **Frontend:** The client-side visual user interface of ASTRA that runs in the developer's web browser (built with React 18, Vite, and TailwindCSS).

### G
* **Gemini (Google Gemini):** Google's state-of-the-art Generative AI Large Language Model, used by ASTRA as its sole external LLM for complex semantic bug repair.

### H
* **HMAC (Hash-based Message Authentication Code):** A cryptographic technique combining a secret key with message data (e.g. HMAC-SHA256) to prove that a webhook genuinely originated from GitHub and was not tampered with.
* **HTTP Status Code:** A 3-digit number returned by a server indicating the outcome of a request (`200 OK`, `201 Created`, `401 Unauthorized`, `403 Forbidden`, `404 Not Found`, `422 Unprocessable Entity`).

### J
* **Joblib:** A Python library used for lightweight, fast serialization and deserialization of machine learning model artifacts (`.joblib` files).
* **JWT (JSON Web Token):** A compact, URL-safe token format used to transmit cryptographically signed identity claims between client and server.

### M
* **Machine Learning:** A branch of artificial intelligence where statistical models (like XGBoost) learn patterns from historical training data to make predictions without being explicitly hardcoded.
* **Migration:** A version-controlled script (managed by Alembic) that modifies database structures (adding columns, tables, or indexes) safely over time.
* **Model (Database):** A Python class (inheriting from SQLAlchemy `Base`) that maps directly to a PostgreSQL database table.
* **MTTR (Mean Time to Remediation):** The average duration required from when a bug or defect is first detected to when a verified patch is merged.
* **Mutator:** A code transformation engine in ASTRA's Automated Program Repair pipeline that modifies an AST to fix a specific bug class (e.g. `NullSafetyGuardMutator`).

### O
* **ORM (Object-Relational Mapping):** A programming technique (like SQLAlchemy) that allows querying and manipulating a database using object-oriented Python classes instead of writing raw SQL.

### P
* **Patch / Unified Diff:** A standard text format showing additions (`+`) and deletions (`-`) required to transform source code from a buggy state to a fixed state.
* **Primary Key (PK):** A unique identifier column in a database table that guarantees every single row can be uniquely identified.
* **Pydantic:** A data parsing and validation library for Python that uses type annotations to ensure incoming and outgoing JSON data adheres to strict schemas.
* **pytest:** The industry-standard Python test runner used to discover and execute ASTRA's test suite.

### R
* **RBAC (Role-Based Access Control):** A security mechanism where system permissions are assigned to roles (`ADMIN`, `DEVELOPER`, `TESTER`, `VIEWER`), and users are assigned to roles.
* **Redis:** An open-source, in-memory key-value data store used in ASTRA as a Celery message broker and a fast JWT denylist cache.
* **Regression Test:** A test executed to ensure that a new code change or bug fix did not accidentally break existing working features.
* **Repository (Git):** A storage space where project files and the complete history of their code changes are tracked using Git.
* **Root Cause Analysis (RCA):** The systematic process of identifying the fundamental, underlying cause of a software crash rather than just treating symptoms.

### S
* **Sandbox:** A restricted, resource-isolated container environment used to execute untrusted code without risking the host server's network or filesystem.
* **Schema (Pydantic):** A data definition class that validates the shape, types, and constraints of HTTP request payloads and responses.
* **SQLAlchemy:** The Python SQL toolkit and Object-Relational Mapper that provides full-featured database access for ASTRA.

### T
* **Tenant Isolation:** A security boundary ensuring that users belonging to one organization or project can never see or touch another organization's data.
* **Traceback:** A report showing the active function call stack frames at the moment an unhandled exception crashed an application.

### W
* **Webhook:** An automated HTTP `POST` notification sent from an external service (like GitHub) to ASTRA in real time when an event happens.

### X
* **XGBoost (Extreme Gradient Boosting):** An open-source machine learning algorithm based on gradient-boosted decision trees, used by ASTRA to prioritize test execution.

### Z
* **Zero-Observed-Regression Gate:** A mathematical safety gate in ASTRA's repair pipeline that evaluates candidate patches against regression suites, rejecting any patch that causes existing tests to fail.
