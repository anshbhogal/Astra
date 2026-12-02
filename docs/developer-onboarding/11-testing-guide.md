# 11 — Testing Guide for Developers

Welcome to Chapter 11! Testing is the backbone of ASTRA. Because ASTRA is a platform designed to test other software, our own test suite must adhere to the highest engineering standards.

In this chapter, you will learn how tests are structured, how to run individual tests, how to run the full regression suite, and how to interpret test results.

---

## 1. What Are Automated Tests and Why Do We Have Them?

An **automated test** is a small Python program that executes a specific piece of ASTRA code with known inputs and verifies that the output matches expectations.

We run tests for three critical reasons:
1. **Prevent Regressions:** When you modify a file in `engine/repair/`, you want to be 100% certain you didn't accidentally break test prioritization or user login.
2. **Document Expected Behavior:** Reading a test in `backend/tests/security/test_repair_auth.py` is the fastest way to understand how repair permissions are supposed to work.
3. **Continuous Integration (CI):** Every Pull Request runs the entire test suite in Docker before code can be merged to `main`.

---

## 2. Test Suite Organization

ASTRA's test suite contains **81 distinct test files** (310 collected test items) organized into two main locations:

```text
ASTRA/
├── backend/tests/          # Web API, database, security, and integration tests (39 files)
│   ├── security/           # 13 dedicated security hardening test files
│   │   ├── test_auth_backdoor.py
│   │   ├── test_jwt_revocation.py
│   │   ├── test_repair_auth.py
│   │   ├── test_repair_webhook.py
│   │   ├── test_sandbox_isolation.py
│   │   ├── test_tenant_isolation.py (81 parameterized items)
│   │   └── ...
│   ├── test_auth.py        # User login, registration, and profile tests
│   ├── test_projects.py    # Project CRUD and membership tests
│   ├── test_phase12_apr_api.py # APR router integration tests
│   ├── test_gemini_integration.py # Dedicated Gemini provider integration tests
│   └── conftest.py         # Pytest fixtures (async test engine, db_session, test client)
└── engine/tests/           # Pure engine, parser, generator, and ML tests (42 files)
    ├── test_python_ast_parser.py # Python AST extraction tests
    ├── test_suite_generator.py   # Boundary & combinatorial generator tests
    ├── test_automated_program_repair.py # 18 APR engine unit tests
    ├── test_prioritization_ml.py # XGBoost model train/predict & APFD tests
    └── test_benchmark_apps.py    # Injected fault tests across 4 microservices
```

### Test Modality Definitions
* **Unit Tests (e.g. `engine/tests/`):** Test an isolated function or class (like `NullSafetyGuardMutator`) in memory without databases or networks. They run in milliseconds.
* **Integration Tests (e.g. `tests/test_phase12_apr_api.py`):** Test multiple components working together (e.g. FastAPI router calling a service and saving to an in-memory SQLite database).
* **Security Tests (e.g. `tests/security/`):** Explicitly test negative boundaries (e.g. attempting to bypass login, sending forged webhooks, or accessing another tenant's project).
* **End-to-End Tests (e.g. `tests/test_phase6_e2e_integration.py`):** Test complete user workflows across multi-step pipelines.

---

## 3. How to Execute Tests

All tests should be executed **inside the Docker container** (`astra_backend`) to guarantee an identical Linux runtime environment:

### A. Run the Full Regression Suite (All 81 Files / 310 Items)
```bash
docker exec -e PYTHONPATH=/app astra_backend python -m pytest tests/ engine/tests/ -q
```
* **Execution Duration:** ~264 seconds (~4.5 minutes).
* **Expected Output:**
  ```text
  .....................................sss................................ [ 23%]
  ........................................................................ [ 46%]
  ........................................................................ [ 69%]
  ........................................................................ [ 92%]
  ......................                                                   [100%]
  ================ 307 passed, 3 skipped, 23 warnings in 264.82s ================
  ```

### B. Run a Specific Test File
When actively developing a feature, you do not need to wait 4 minutes for all 310 tests. Run only the relevant test file:

```bash
# Run only Gemini integration tests (takes < 1 second!)
docker exec -e PYTHONPATH=/app astra_backend python -m pytest tests/test_gemini_integration.py -v

# Run only APR engine tests
docker exec -e PYTHONPATH=/app astra_backend python -m pytest engine/tests/test_automated_program_repair.py -v

# Run only Authentication tests
docker exec -e PYTHONPATH=/app astra_backend python -m pytest tests/test_auth.py -v
```

### C. Run a Single Test Function
You can target a single test function using the `::` syntax:

```bash
docker exec -e PYTHONPATH=/app astra_backend python -m pytest tests/test_gemini_integration.py::test_gemini_provider_secret_redaction -v
```

---

## 4. Understanding Test Results & Known Limitations

When you run the test suite, you will see three statuses:

### 1. Passed Tests (307 Items)
All 307 active test cases pass cleanly with zero failures and zero assertion errors.

### 2. Skipped Tests (3 Items)
Three tests in `tests/security/test_sandbox_isolation.py` are reported as skipped:
```text
SKIPPED [3] tests/security/test_sandbox_isolation.py:17: docker python library not installed
```
* **Why are they skipped?** These 3 tests (`test_sandbox_network_isolation_blocks_egress`, `test_sandbox_memory_bomb_contained_by_cgroups`, `test_sandbox_fork_bomb_contained_by_pid_limits`) use `import docker` to directly control the Docker daemon from Python. Because the `docker` Python package is not installed in the `astra_backend` test container, line 17 (`if docker is None: pytest.skip(...)`) skips them.
* **Honest Limitation:** Physical cgroup memory limit enforcement (512MB OOM termination), PID limits under fork bombs, and network egress blocking (`network_mode="none"`) remain **unverified** by active test execution in this suite.

### 3. Warnings (23 Warnings)
Pytest records 23 warnings:
* **17 PytestCollectionWarnings:** Pytest notices classes named `TestSuite`, `TestCase`, `TestRunStatus`, etc., having `__init__` constructors. These are SQLAlchemy database models and dataclasses, not test classes. Pytest correctly skips them.
* **3 Deprecation Warnings:** Minor library deprecations (`starlette` multipart, `pydantic` ConfigDict, `httpx` per-request cookies).
* **3 Asyncio RuntimeWarnings:** Unawaited asyncpg connection cancellation coroutines during async session teardown in `tests/conftest.py`.

### 4. Live Gemini API Status
* All 9 Gemini integration tests in `test_gemini_integration.py` use **mocked HTTP responses**.
* **No live external API calls were made to Google Gemini during automated testing.** Live external model inference against Google servers remains unverified in this test suite.

---

## 5. How to Debug a Failing Test

If a test fails while you are working on a feature:

1. **Run with Verbose Output (`-v`) and Show Locals (`-l`):**
   ```bash
   docker exec -e PYTHONPATH=/app astra_backend python -m pytest tests/my_test.py -v -l
   ```
2. **Show Standard Output (`-s`):**
   By default, pytest suppresses `print()` statements. Use `-s` to see your debug prints:
   ```bash
   docker exec -e PYTHONPATH=/app astra_backend python -m pytest tests/my_test.py -s
   ```
3. **Drop into the Python Debugger on Failure (`--pdb`):**
   If you run pytest locally outside Docker, `--pdb` opens an interactive debugging prompt right at the line where the assertion failed:
   ```bash
   pytest tests/my_test.py --pdb
   ```

---

**Next Up:** In [Chapter 12: Debugging Guide](12-debugging-guide.md), we provide practical troubleshooting recipes for common system errors!
