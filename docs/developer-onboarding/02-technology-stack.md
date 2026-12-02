# 02 — Technology Stack

Welcome to Chapter 2! ASTRA is a full-stack, distributed engineering system. In this chapter, we will break down every major technology used in the repository in plain English. 

If you are new to backend development, don't worry! We explain every technical concept with real-world analogies before diving into how ASTRA uses it.

---

## 1. Core Technical Concepts Explained Simply

Before looking at the libraries, let's understand the 8 core concepts that power modern cloud applications:

| Concept | What It Means in Simple English | Real-World Analogy |
|---|---|---|
| **API (Application Programming Interface)** | A defined set of rules that lets different software programs talk to each other over a network. | A waiter in a restaurant taking your order to the kitchen and bringing your food back. |
| **Database** | A structured, permanent storage system running on a server that keeps data safe even when servers reboot. | A secure digital filing cabinet with organized drawers and folders. |
| **ORM (Object-Relational Mapping)** | A software bridge that lets you work with database tables using regular Python classes instead of writing raw SQL queries. | A universal translator that lets a Python speaker talk seamlessly to a SQL database. |
| **Background Worker** | A separate process that handles long, heavy computing tasks in the background without freezing the web server. | A kitchen prep cook who chops 50 lbs of onions in the back while the cashier quickly takes customer orders at the front counter. |
| **Container (Docker)** | A lightweight, standardized package containing an application and all its required files and dependencies so it runs identically on any computer. | A shipping container that fits cleanly onto any cargo ship, train, or truck anywhere in the world. |
| **Webhook** | An automated HTTP message sent from one system to another as soon as an event happens (an "event listener"). | A doorbell that rings your phone the exact second a delivery driver drops off a package at your porch. |
| **Machine Learning Model** | A mathematical algorithm trained on historical data to recognize patterns and make intelligent predictions on new data. | An experienced weather forecaster who predicts whether it will rain today by comparing humidity and wind patterns to the last 10 years of data. |
| **Sandbox** | A secure, isolated environment designed to run untrusted or potentially dangerous code without risking the host machine. | A sealed glass chemistry laboratory with ventilation hoods and blast shields where hazardous experiments are conducted safely. |

---

## 2. ASTRA Technology Stack Overview

Below is the complete inventory of technologies verified in ASTRA's codebase:

| Technology | What It Is | Why ASTRA Uses It | Where in the Codebase | Beginner-Friendly Example of Its Job |
|---|---|---|---|---|
| **Python 3.11** | High-level, readable programming language. | Excellent standard library for Abstract Syntax Tree (`ast`) parsing, vast AI/ML ecosystem, and clean async syntax. | `backend/`, `engine/`, `ml/`, `sandbox_runner/` | Runs the core logic: parsing code, generating tests, and computing diffs. |
| **FastAPI** | Modern, high-performance web framework for Python. | Native asynchronous (`async`/`await`) request handling, automatic OpenAPI/Swagger documentation, and fast JSON serialization. | `backend/app/main.py`, `backend/app/api/v1/` | Listens for HTTP requests (like `POST /api/v1/projects`), checks permissions, and returns JSON responses. |
| **PostgreSQL 16** | Powerful, reliable open-source relational database. | ACID compliance, strong relational integrity (foreign keys), composite indexes, and complex queries. | Docker container `astra_postgres` (port 5433 host, 5432 container) | Stores permanent records: users, projects, test runs, defects, repair candidates, and pull requests. |
| **SQLAlchemy 2.0** | Python ORM and Database Toolkit. | Allows querying the database using async Python objects (`AsyncSession`, `select()`) with type safety. | `backend/app/db/session.py`, `backend/app/models/` | Lets you write `await db.execute(select(Project))` instead of `SELECT * FROM projects;`. |
| **Alembic** | Database migration tool for SQLAlchemy. | Tracks and applies database schema changes over time across development, testing, and production. | `backend/app/db/migrations/`, `backend/alembic.ini` | Adds a new column (like `gemini_model`) to PostgreSQL safely without losing existing user data. |
| **Redis 7** | In-memory key-value data store. | Lightning-fast message broker and in-memory cache. | Docker container `astra_redis` (port 6379) | Acts as the task queue for Celery workers and holds blacklisted JWT tokens during logout. |
| **Celery** | Distributed background task queue. | Offloads heavy operations (static analysis, test execution, ML model training) from web requests. | `backend/app/core/celery_app.py`, `backend/app/tasks/` | Takes a 2-minute project analysis job and runs it in the background while the user gets an instant `202 Accepted` response. |
| **Docker & Compose** | Container virtualization platform. | Packages backend, worker, database, cache, frontend, and sandbox runner into reproducible containers. | `docker-compose.yml`, `backend/Dockerfile`, `sandbox_runner/Dockerfile` | Boots the entire 6-container platform with a single terminal command: `docker compose up -d`. |
| **React 18 & TypeScript** | Component-based frontend library with static typing. | Builds an interactive, single-page web user interface with type safety. | `frontend/src/` | Renders the web dashboard, real-time defect cards, knowledge graphs, and side-by-side diff viewers. |
| **Vite & TailwindCSS** | Frontend build tool and utility-first CSS framework. | Instant development server hot-reloading and clean, modern user interface design. | `frontend/vite.config.ts`, `frontend/tailwind.config.js` | Compiles TypeScript files in milliseconds and provides styling classes like `bg-slate-900 text-white`. |
| **XGBoost & scikit-learn** | High-performance gradient boosted decision tree library. | Predicts test failure probabilities based on 7 historical features to optimize test execution order. | `ml/prioritization/prioritizer.py`, `ml/models/` | Takes 100 tests and sorts them so the top 10 tests catch 85% of bugs, cutting test run time. |
| **Google Gemini API** | Advanced Generative AI Large Language Model. | Acts as ASTRA's single external LLM for complex semantic code understanding and repair patch synthesis. | `engine/intelligence/providers/gemini.py`, `engine/repair/llm_synthesizer.py` | Writes a multi-line code fix when simple deterministic rule mutators cannot fix a complex logic bug. |
| **pytest 9.1** | Industry-standard Python testing framework. | Discovers and executes unit, integration, and security tests with assertions and fixtures. | `backend/tests/`, `engine/tests/` | Runs all 310 automated tests to verify that changes haven't broken any part of ASTRA. |
| **Pydantic v2** | Data validation and parsing library. | Enforces strict data types and JSON schemas on incoming HTTP requests and outgoing responses. | `backend/app/schemas/` | Rejects invalid requests with a `422 Unprocessable Entity` error before bad data reaches the database. |
| **HTTPX** | Asynchronous HTTP client for Python. | Sends non-blocking HTTP requests to external services (like Google Gemini or internal sandbox runners). | `engine/intelligence/providers/gemini.py`, `engine/execution/sandbox_client.py` | Makes web requests asynchronously without freezing the FastAPI event loop. |
| **SlowAPI** | API rate-limiting library for FastAPI. | Protects authentication and repair endpoints against brute-force attacks and denial-of-service. | `backend/app/core/rate_limit.py`, `backend/app/api/v1/auth.py` | Blocks an attacker's IP address if they try to guess passwords more than 5 times in a minute. |

---

## 3. How the Pieces Fit Together

Here is a simplified high-level diagram showing how these technologies collaborate:

```mermaid
graph LR
    Browser["User Browser (React + Vite)"] -- "HTTP JSON / REST" --> Backend["FastAPI Backend (Python 3.11)"]
    Backend -- "SQLAlchemy ORM" --> DB[("PostgreSQL 16")]
    Backend -- "Enqueue Tasks" --> Redis[("Redis 7 Broker")]
    Redis -- "Fetch Tasks" --> Worker["Celery Background Worker"]
    Worker -- "Execute Tests" --> Sandbox["Sandbox Runner (Docker)"]
    Worker -- "Predict Priority" --> ML["XGBoost Prioritizer"]
    Worker -- "Semantic Repair" --> Gemini["Google Gemini API"]
```

1. **The User** clicks a button in the **React** frontend.
2. **FastAPI** validates the request with **Pydantic** and checks permissions.
3. If it's a quick request (like fetching user profile), FastAPI queries **PostgreSQL** via **SQLAlchemy** and responds immediately.
4. If it's a heavy job (like analyzing a repository), FastAPI sends a message to **Redis** and returns a job ID.
5. The **Celery Worker** picks up the job from Redis, runs the **Python Engine**, calls **XGBoost** for test ordering, and executes tests in **Docker**.
6. If a complex patch is required, the worker securely calls **Google Gemini** over HTTP.

---

**Next Up:** In [Chapter 3: Project Structure](03-project-structure.md), we will take a tour of the actual folders and files on your hard drive!
