# 12 — Debugging and Troubleshooting Guide

Welcome to Chapter 12! When software misbehaves, inexperienced developers often panic and start randomly editing files hoping something works. Experienced developers do the opposite: **they read the logs, form a hypothesis, isolate the component, and inspect the exact error message.**

In this chapter, you will find concrete troubleshooting recipes for the most common issues you might encounter in ASTRA.

---

## 1. The Universal Debugging Rule: Check Container Logs First!

Because ASTRA runs across 6 Docker containers, the answer to almost every problem is recorded in Docker logs:

```bash
# View recent logs from the backend
docker logs --tail 100 astra_backend

# Follow live backend logs in real-time
docker logs -f astra_backend

# View Celery background worker logs
docker logs --tail 100 astra_celery

# View PostgreSQL logs
docker logs --tail 100 astra_postgres

# View Frontend logs
docker logs --tail 100 astra_frontend
```

---

## 2. Troubleshooting Recipes

### Recipe 1: Backend Fails to Start (`astra_backend` exited)
* **Symptom:** `http://localhost:8000` does not respond; `docker compose ps` shows `astra_backend` status as `Exited (1)`.
* **Where to Look:** Run `docker logs astra_backend`.
* **Common Causes:**
  1. **Python Syntax or Import Error:** A syntax error or missing import in `backend/app/main.py` or any imported router. Look for a `SyntaxError`, `ImportError`, or `NameError` at the very bottom of the logs.
  2. **Missing Configuration Key:** If a new required setting was added to `backend/app/core/config.py` without a default value, Pydantic's `ValidationError` will crash the server on boot. Check your `.env` file!
  3. **Port Conflict:** Another application on your computer is already using port 8000. Run `netstat -ano | findstr :8000` on Windows to find which process is holding port 8000.

---

### Recipe 2: Database Connection Refused (`connection to server at "postgres" failed`)
* **Symptom:** Backend logs show `asyncpg.exceptions.CannotConnectNowError` or `ConnectionRefusedError: [Errno 111] Connection refused`.
* **Where to Look:** `docker logs astra_postgres`.
* **Common Causes:**
  1. **Postgres is still booting:** PostgreSQL takes 3–5 seconds to initialize on a cold boot. Wait 5 seconds and check again.
  2. **Wrong Credentials in `.env`:** The `DATABASE_URL` in `.env` does not match `POSTGRES_USER` or `POSTGRES_PASSWORD`.
  3. **Port Conflict on 5433:** If you have another local PostgreSQL instance installed on your host machine using port 5432 or 5433.

---

### Recipe 3: Celery Background Tasks Are Never Executed
* **Symptom:** An API call returns `HTTP 202 Accepted` with a `task_id`, but the job stays in `PENDING` status forever. Discovered endpoints or test runs never appear.
* **Where to Look:** `docker logs astra_celery` and `docker logs astra_redis`.
* **Common Causes:**
  1. **Celery Worker is Not Running:** Run `docker compose ps` to ensure `astra_celery` is `Up`.
  2. **Redis Connection Lost:** Ensure `astra_redis` is healthy.
  3. **Task Import Error:** If a newly defined Celery task was not imported in `backend/app/core/celery_app.py`, Celery does not register the task name and ignores the message. Check for `Received unregistered task of type...` in Celery logs.

---

### Recipe 4: Database Migration Failure (`alembic.util.exc.CommandError`)
* **Symptom:** Running `alembic upgrade head` fails with a SQL error or duplicate column error.
* **Where to Look:** Terminal output where `alembic upgrade head` was executed.
* **Common Causes:**
  1. **Multiple Heads:** If two developers created migration files on different branches, Alembic will report `Multiple head revisions are present`. Fix by creating a merge revision:
     ```bash
     docker exec astra_backend alembic merge heads -m "merge conflicting branches"
     ```
  2. **Schema Drift:** A column was added directly to PostgreSQL by hand without a migration file.

---

### Recipe 5: 401 Unauthorized or 403 Forbidden on API Requests
* **Symptom:** The API returns `{"detail": "Could not validate credentials"}` or `{"detail": "Not enough permissions"}`.
* **Where to Look:**
  1. Check if the `Authorization: Bearer <token>` header is being sent.
  2. The JWT token expired (default TTL is 15 minutes). Log in again to get a fresh token.
  3. Check the user's role in the database:
     ```bash
     docker exec -it astra_postgres psql -U astra_user -d astra_db -c "SELECT id, email, role, is_approved FROM users;"
     ```
     If `is_approved` is `f`, an Admin must approve the user. If `role` is `VIEWER`, they cannot execute mutations.

---

### Recipe 6: 422 Unprocessable Entity Errors
* **Symptom:** FastAPI rejects your `POST` or `PUT` request with HTTP status 422.
* **Where to Look:** The JSON response body! FastAPI tells you the exact field that failed:
  ```json
  {
    "detail": [
      {
        "loc": ["body", "repository_url"],
        "msg": "field required",
        "type": "value_error.missing"
      }
    ]
  }
  ```
* **Solution:** Inspect the corresponding Pydantic schema in `backend/app/schemas/` to ensure your request JSON matches the required field names and types.

---

### Recipe 7: Google Gemini API Errors
* **Symptom:** Automated repair reports failure or logs `rate limit exceeded (HTTP 429)`.
* **Where to Look:** `docker logs astra_backend` or `docker logs astra_celery`.
* **Common Causes:**
  1. **Unconfigured Key:** If `GEMINI_API_KEY` is empty in `.env`, ASTRA honestly logs `"Gemini API Key missing or not configured"` and falls back to deterministic repair.
  2. **Rate Limits (HTTP 429):** Free-tier Gemini accounts have strict requests-per-minute quotas. ASTRA's `GeminiProvider` catches this safely without crashing.
  3. **Network Firewall:** If running inside an isolated corporate intranet where `generativelanguage.googleapis.com` is blocked.

---

### Recipe 8: Frontend Shows Blank White Screen
* **Symptom:** [http://localhost:3000](http://localhost:3000) opens but renders an empty white page.
* **Where to Look:** Open your browser's Developer Tools (Press `F12` $\rightarrow$ Console tab).
* **Common Causes:**
  1. **Uncaught JavaScript Error:** A component tried to access `undefined.property` before data finished loading from the API.
  2. **API Down / CORS Error:** The backend on port 8000 is not reachable, or `CORS_ORIGINS` in `.env` does not include `http://localhost:3000`.

---

**Next Up:** In [Chapter 13: Code Navigation Examples](13-code-navigation-examples.md), we walk you through 10 concrete code-tracing examples!
