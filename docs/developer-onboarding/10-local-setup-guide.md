# 10 — Local Development Setup Guide

Welcome to Chapter 10! In this chapter, we will walk you through setting up and running ASTRA on your local development machine from scratch.

By the end of this guide, all 6 containers will be running healthy, the database will be migrated, and you will be able to log in to the web dashboard.

---

## 1. Prerequisites & Required Tools

Before starting, install the following software on your computer:

| Tool | Minimum Version | Purpose | Download Link |
|---|---|---|---|
| **Git** | 2.40+ | Version control for cloning and branching. | [git-scm.com](https://git-scm.com/) |
| **Docker Desktop** | 4.25+ | Container virtualization engine. | [docker.com](https://www.docker.com/products/docker-desktop/) |
| **Python** | 3.11.x | Local script execution and linting. | [python.org](https://www.python.org/) |
| **Node.js & npm** | Node 18+ / npm 9+ | (Optional for local frontend development outside Docker). | [nodejs.org](https://nodejs.org/) |

> [!IMPORTANT]
> **Docker Desktop must be running** before executing any `docker` or `docker compose` commands. On Windows, make sure WSL2 backend is enabled in Docker Desktop settings.

---

## 2. Step 1: Clone the Repository

Open your terminal (PowerShell on Windows, or Bash/Zsh on macOS/Linux) and navigate to your preferred code directory:

```bash
# Clone the ASTRA repository
git clone https://github.com/your-org/Astra.git

# Move into the project directory
cd Astra
```

* **Where to run:** Host terminal.
* **Why it's required:** Downloads the entire project source code, configurations, and Docker recipes to your local machine.

---

## 3. Step 2: Configure Environment Variables (`.env`)

ASTRA uses environment variables to configure database credentials, secret keys, and external API integrations safely without hardcoding secrets.

The repository includes a template file named `.env.example`. Copy it to create your local `.env`:

```bash
# On Windows (PowerShell)
Copy-Item .env.example .env

# On macOS / Linux
cp .env.example .env
```

### Understanding Key Variables in `.env`
Open `.env` in your text editor. Here are the core settings:

```env
# Database Settings (Mandatory)
POSTGRES_DB=astra_db
POSTGRES_USER=astra_user
POSTGRES_PASSWORD=astra_secret_password
DATABASE_URL=postgresql+asyncpg://astra_user:astra_secret_password@postgres:5432/astra_db

# Redis & Celery (Mandatory)
REDIS_URL=redis://redis:6379/0
CELERY_BROKER_URL=redis://redis:6379/0
CELERY_RESULT_BACKEND=redis://redis:6379/1

# Security & Tokens (Mandatory)
JWT_SECRET=super_secure_astra_jwt_secret_key_change_in_production_2026
JWT_ALGORITHM=HS256
ACCESS_TOKEN_EXPIRE_MINUTES=15
GITHUB_WEBHOOK_SECRET=astra_secure_webhook_key_64chars_dev_environment_2026

# External AI Configuration (Optional)
# If left blank, ASTRA runs completely offline using deterministic mutators!
GEMINI_API_KEY=
GEMINI_MODEL=gemini-1.5-flash
```

> [!TIP]
> **Mandatory vs. Optional:** You do **not** need a Google Gemini API key to run ASTRA locally! All deterministic AST analysis, test generation, XGBoost prioritization, and deterministic repair mutators function 100% offline without an API key.

---

## 4. Step 3: Start the Docker Infrastructure

Start all 6 containerized services in the background:

```bash
docker compose up -d
```

* **What this does:**
  1. Builds the `astra-backend` image (Python 3.11 FastAPI).
  2. Builds the `astra-frontend` image (Vite + React).
  3. Pulls `postgres:16-alpine` and `redis:7-alpine`.
  4. Starts all containers on an internal isolated network named `astra-network`.
  5. Runs containers in detached (`-d`) mode so your terminal remains free.
* **Where to run:** Project root directory (`Astra/`).

---

## 5. Step 4: Verify Container Health

Check that all containers have booted and are healthy:

```bash
docker compose ps
```

You should see 6 containers running:

```text
NAME                   IMAGE                  STATUS                    PORTS
astra_backend          astra-backend          Up 2 minutes (healthy)   0.0.0.0:8000->8000/tcp
astra_celery           astra-backend          Up 2 minutes              8000/tcp
astra_frontend         astra-frontend         Up 2 minutes (healthy)   0.0.0.0:3000->3000/tcp
astra_postgres         postgres:16-alpine     Up 2 minutes (healthy)   127.0.0.1:5433->5432/tcp
astra_redis            redis:7-alpine         Up 2 minutes (healthy)   127.0.0.1:6379->6379/tcp
astra_sandbox_runner   astra-sandbox_runner   Up 2 minutes              8001/tcp
```

### Checking the Health Probe
You can verify the backend is ready by sending a request to the `/health` endpoint:

```bash
curl http://localhost:8000/health
```

Expected JSON response:
```json
{"status":"healthy","database":"connected","redis":"connected"}
```

---

## 6. Step 5: Run Database Migrations

The database tables are automatically managed via Alembic. Ensure all schema tables are created by running:

```bash
docker exec astra_backend alembic upgrade head
```

* **What this does:** Applies all pending migration scripts inside the PostgreSQL database container.
* **Why it's required:** Creates all tables (`users`, `projects`, `test_suites`, `g2_defects`, `g2_repair_jobs`, etc.) if they do not exist.

---

## 7. Step 6: Access the Application

Open your browser and navigate to the services:

* **Web UI Dashboard:** [http://localhost:3000](http://localhost:3000)
* **Backend API Documentation (Swagger / OpenAPI):** [http://localhost:8000/docs](http://localhost:8000/docs)
* **API Redoc:** [http://localhost:8000/redoc](http://localhost:8000/redoc)

### Default Development Credentials
If you have seeded the development database:
* **Admin User:** `admin@astra.local` / `AdminSecret123!`
* **Developer User:** `dev@astra.local` / `DevSecretPassword123!`

---

## 8. Stopping the Application Safely

When you are done developing for the day, stop the containers cleanly:

```bash
# Stops and removes containers while preserving database volume data
docker compose down
```

> [!CAUTION]
> Never use `docker compose down -v` unless you intentionally want to delete your entire database! The `-v` flag deletes named Docker volumes (`postgres_data`).

---

**Next Up:** In [Chapter 11: Testing Guide](11-testing-guide.md), we learn how to run the automated test suite and write new tests!
