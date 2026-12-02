# 14 — Beginner Learning Roadmap

Welcome to Chapter 14! Joining a complex distributed codebase can feel like drinking from a firehose. 

To help you gain confidence step by step, we have designed a **10-stage progressive learning roadmap**. Each stage takes a few hours to a few days, provides specific ASTRA files to read, key concepts to master, and a safe, practical exercise.

> [!NOTE]
> **Feature Freeze Policy:** All practical exercises are non-destructive and adhere to ASTRA's Feature Freeze policy. They focus on verification, testing, and understanding rather than introducing unapproved major architecture changes.

---

## Stage 1: Understand the Project Mission and High-Level Workflows
* **Goal:** Understand what ASTRA does, why it exists, and who uses it.
* **What to Learn:** The end-to-end journey of a project: Analysis $\rightarrow$ Test Synthesis $\rightarrow$ Prioritization $\rightarrow$ Execution $\rightarrow$ Defect Triage $\rightarrow$ Repair $\rightarrow$ Verification.
* **ASTRA Files to Read:**
  * [`docs/developer-onboarding/01-introduction-to-astra.md`](01-introduction-to-astra.md)
  * [`docs/developer-onboarding/04-system-architecture.md`](04-system-architecture.md)
* **What You Should Be Able to Explain:**
  1. What does the acronym ASTRA stand for?
  2. How does ASTRA differ from running `pytest` manually?
  3. What is the Zero-Observed-Regression Gate?
* **Practical Exercise:** Log into the local web dashboard at `http://localhost:3000`. Navigate through the sidebar: Projects, Defect Dashboard, and Admin Dashboard.

---

## Stage 2: Master the Project Folder Structure
* **Goal:** Navigate the filesystem confidently without getting lost.
* **What to Learn:** The separation of concerns between `backend/`, `engine/`, `frontend/`, and `ml/`.
* **ASTRA Files to Read:**
  * [`docs/developer-onboarding/03-project-structure.md`](03-project-structure.md)
  * [`backend/app/main.py`](file:///d:/Astra/backend/app/main.py)
  * [`docker-compose.yml`](file:///d:/Astra/docker-compose.yml)
* **What You Should Be Able to Explain:**
  1. Where are the API routes defined?
  2. Where does core AST code parsing logic live?
  3. Where are database models located?
* **Practical Exercise:** Locate 3 files on your disk: the user model, the Gemini provider driver, and the XGBoost prioritizer.

---

## Stage 3: Python, FastAPI, and Database Fundamentals in ASTRA
* **Goal:** Understand async Python, Pydantic validation, and SQLAlchemy ORM.
* **What to Learn:** `async`/`await` syntax, Pydantic `BaseModel`, and SQLAlchemy `AsyncSession`.
* **ASTRA Files to Read:**
  * [`backend/app/models/domain.py`](file:///d:/Astra/backend/app/models/domain.py) (lines 1–150: User and Project models)
  * [`backend/app/schemas/project.py`](file:///d:/Astra/backend/app/schemas/project.py)
  * [`backend/app/db/session.py`](file:///d:/Astra/backend/app/db/session.py)
* **What You Should Be Able to Explain:**
  1. What is the difference between a Pydantic schema and a SQLAlchemy model?
  2. Why do we write `await db.execute()` instead of `db.execute()`?
* **Practical Exercise:** In `backend/app/schemas/project.py`, inspect `ProjectCreate`. What happens if someone tries to create a project with an empty string for `name`?

---

## Stage 4: Authentication and Role-Based Access Control (RBAC)
* **Goal:** Learn how security, JWT tokens, and user permissions work.
* **What to Learn:** Password hashing with bcrypt, JWT claims, token expiration, and role hierarchy.
* **ASTRA Files to Read:**
  * [`backend/app/core/security.py`](file:///d:/Astra/backend/app/core/security.py)
  * [`backend/app/core/rbac.py`](file:///d:/Astra/backend/app/core/rbac.py)
  * [`backend/app/api/v1/auth.py`](file:///d:/Astra/backend/app/api/v1/auth.py)
* **What You Should Be Able to Explain:**
  1. How does `get_current_user` verify identity?
  2. What are the differences between an `ADMIN`, `DEVELOPER`, `TESTER`, and `VIEWER`?
* **Practical Exercise:** Run the auth security test suite:
  ```bash
  docker exec -e PYTHONPATH=/app astra_backend python -m pytest tests/test_auth.py -v
  ```

---

## Stage 5: Static Repository Analysis & Knowledge Graphs
* **Goal:** Understand how ASTRA analyzes source code using Python AST.
* **What to Learn:** Python's `ast` module, Node visitors, function extraction, and call graphs.
* **ASTRA Files to Read:**
  * [`engine/analyzer/parsers/python_ast.py`](file:///d:/Astra/engine/analyzer/parsers/python_ast.py)
  * [`engine/analyzer/knowledge_graph.py`](file:///d:/Astra/engine/analyzer/knowledge_graph.py)
* **What You Should Be Able to Explain:**
  1. What is an AST node?
  2. How does ASTRA find routes decorated with `@router.get` without executing the file?
* **Practical Exercise:** Run the Python AST parser unit test:
  ```bash
  docker exec -e PYTHONPATH=/app astra_backend python -m pytest engine/tests/test_python_ast_parser.py -v
  ```

---

## Stage 6: Test Generation and Execution
* **Goal:** Understand automated test synthesis and isolated execution.
* **What to Learn:** Boundary value generation, pairwise combinatorial permutations, and sandbox containment.
* **ASTRA Files to Read:**
  * [`engine/generator/suite_generator.py`](file:///d:/Astra/engine/generator/suite_generator.py)
  * [`engine/execution/sandbox_client.py`](file:///d:/Astra/engine/execution/sandbox_client.py)
  * [`sandbox_runner/main.py`](file:///d:/Astra/sandbox_runner/main.py)
* **What You Should Be Able to Explain:**
  1. How does `suite_generator.py` decide what inputs to test?
  2. Why must untrusted tests execute in an isolated container?
* **Practical Exercise:** Run the boundary test generator test suite:
  ```bash
  docker exec -e PYTHONPATH=/app astra_backend python -m pytest engine/tests/test_boundary_generators.py -v
  ```

---

## Stage 7: Predictive Machine Learning (XGBoost)
* **Goal:** Understand test prioritization using machine learning.
* **What to Learn:** The 7 historical test features, model serialization with joblib, and APFD calculation.
* **ASTRA Files to Read:**
  * [`ml/prioritization/prioritizer.py`](file:///d:/Astra/ml/prioritization/prioritizer.py)
  * [`ml/dataset/builder.py`](file:///d:/Astra/ml/dataset/builder.py)
  * [`ml/prioritization/evaluator.py`](file:///d:/Astra/ml/prioritization/evaluator.py)
* **What You Should Be Able to Explain:**
  1. What are the 7 features used by the XGBoost model?
  2. What does an APFD score of 0.85 mean?
* **Practical Exercise:** Run the ML prioritization test suite:
  ```bash
  docker exec -e PYTHONPATH=/app astra_backend python -m pytest engine/tests/test_prioritization_ml.py -v
  ```

---

## Stage 8: Automated Program Repair (APR) & Zero-Regression
* **Goal:** Understand how ASTRA synthesizes verified code patches.
* **What to Learn:** Deterministic mutators (`null_guard.py`), AST statement pinpointing, patch validation, regression gate scoring, and Gemini fallback.
* **ASTRA Files to Read:**
  * [`engine/repair/service.py`](file:///d:/Astra/engine/repair/service.py)
  * [`engine/repair/mutators/null_guard.py`](file:///d:/Astra/engine/repair/mutators/null_guard.py)
  * [`engine/repair/regression_gate.py`](file:///d:/Astra/engine/repair/regression_gate.py)
  * [`backend/app/api/v1/repair.py`](file:///d:/Astra/backend/app/api/v1/repair.py)
* **What You Should Be Able to Explain:**
  1. Why do deterministic mutators run before calling Gemini?
  2. What mathematical formula does `ZeroObservedRegressionGate` calculate?
* **Practical Exercise:** Run the 18 APR engine unit tests:
  ```bash
  docker exec -e PYTHONPATH=/app astra_backend python -m pytest engine/tests/test_automated_program_repair.py -v
  ```

---

## Stage 9: Docker, Background Jobs, and CI/CD Webhooks
* **Goal:** Understand distributed container architecture and GitHub webhooks.
* **What to Learn:** `docker-compose.yml`, Redis task queues, Celery workers, and HMAC-SHA256 signature verification.
* **ASTRA Files to Read:**
  * [`docker-compose.yml`](file:///d:/Astra/docker-compose.yml)
  * [`engine/cicd/hmac_validator.py`](file:///d:/Astra/engine/cicd/hmac_validator.py)
  * [`backend/app/tasks/analyzer_tasks.py`](file:///d:/Astra/backend/app/tasks/analyzer_tasks.py)
* **What You Should Be Able to Explain:**
  1. What is the role of Redis in ASTRA?
  2. How does `HMACValidator` prevent forged webhook requests?
* **Practical Exercise:** Run the webhook security tests:
  ```bash
  docker exec -e PYTHONPATH=/app astra_backend python -m pytest tests/security/test_repair_webhook.py -v
  ```

---

## Stage 10: Make a Small, Safe Contribution
* **Goal:** Apply everything you have learned to make a clean, tested contribution.
* **What to Do:**
  1. Create a new git branch: `git checkout -b chore/docs-or-test-enhancement`.
  2. Write a new unit test in `backend/tests/test_gemini_integration.py` or improve docstrings in `engine/repair/mutators/`.
  3. Run the full regression test suite:
     ```bash
     docker exec -e PYTHONPATH=/app astra_backend python -m pytest tests/ engine/tests/ -q
     ```
  4. Ensure all 307 tests pass with zero regressions.
  5. Commit and open a Pull Request for review!

---

Congratulations on completing the roadmap! You are now fully equipped to develop, debug, and contribute to ASTRA.
