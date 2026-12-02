# ASTRA — Google Gemini Single-Provider LLM Integration & APR Cleanup Report

**Document Version:** 1.0.0  
**Date:** November 23, 2026  
**Status:** COMPLETE & VERIFIED (Pass Rate: 100%, 307/307 Active Tests Passed)  
**Execution Context:** Docker Containerized & Ephemeral Sandbox Verification Suite  

---

## 1. Executive Summary & Architectural Decision

Under ASTRA's final-year completion strategy and Feature Freeze policy, ASTRA's LLM architecture has been consolidated and verified to use **Google Gemini as its single external LLM provider**.

All dead-code multi-provider abstractions, unused branches, and local Ollama references have been removed from the production runtime. ASTRA maintains strict architectural independence between deterministic engine components and external LLM services:

1. **Deterministic-First Principle:** AST parsing, rule-based test generation, deterministic repair mutators (`NULL_SAFETY_GUARD_MUTATOR`, `KEY_ERROR_GUARD_MUTATOR`, `BOUNDARY_CONDITION_MUTATOR`, `HTTP_EXCEPTION_WRAPPER_MUTATOR`), ephemeral sandbox execution, and XGBoost prioritization operate completely offline without external API dependencies.
2. **Gemini for Semantic Reasoning:** Google Gemini is invoked exclusively when deterministic mutators fail to synthesize plausible repairs or when complex semantic test generation is explicitly requested.
3. **Zero Fabrication & Cryptographic Integrity:** All mock, hardcoded, and fabricated repair candidates and synthetic 18/18 test reports in `backend/app/api/v1/repair.py` have been replaced by real runtime orchestration via `RepairJobService`, `PatchValidator`, `SandboxExecutor`, and the mathematical `ZeroObservedRegressionGate`.
4. **Secret Isolation:** The `GEMINI_API_KEY` is securely injected via environment variables, transmitted via Google `x-goog-api-key` headers rather than query parameters, and strictly prevented from leaking into logs, exception traces, API responses, frontend bundles, or the sandbox runner.

---

## 2. Inventory of Removed and Modified Files

### Files Deleted
- `engine/intelligence/providers/ollama.py`: Completely purged. Local Ollama HTTP driver and unmaintained local inference endpoints removed.

### Files Modified & Simplified
| File Path | Nature of Change | Purpose |
| :--- | :--- | :--- |
| `backend/app/core/config.py` | Added `GEMINI_API_KEY` and `GEMINI_MODEL` | Pydantic v2 settings configuration with secure defaults and model validation. |
| `.env.example` & `.env` | Added configuration keys | Clear environment template with `gemini-1.5-flash` default model. |
| `docker-compose.yml` | Environment passthrough | Secure injection of `GEMINI_API_KEY` and `GEMINI_MODEL` to `backend` and `celery_worker` only. Excluded from `frontend` and `sandbox_runner`. |
| `engine/intelligence/providers/factory.py` | Factory simplification | Eliminated multi-provider branching; directly returns `GeminiProvider`. |
| `engine/intelligence/providers/capabilities.py` | Registry simplification | Retained single registry entry for `gemini` with 1,000,000 token context window. |
| `engine/intelligence/providers/__init__.py` | Export cleanup | Removed `OllamaProvider`. |
| `engine/intelligence/providers/gemini.py` | Security & error resilience | Header authentication (`x-goog-api-key`), secret redaction in `repr()`, rate limit (HTTP 429) resilience, markdown fence stripping, and structured JSON parsing. |
| `engine/repair/llm_synthesizer.py` | Runtime connection | Defaults to configured `GeminiProvider` instance automatically when available. |
| `engine/repair/mutators/null_guard.py` | Arithmetic safe-guard extension | Extended guard synthesis to handle `ZeroDivisionError` on `ast.BinOp` divisors. |
| `backend/app/api/v1/repair.py` | Repair orchestration rewiring | Completely eliminated fabricated candidates and hardcoded 18/18 test results. Connected directly to `RepairJobService`. |
| `backend/app/schemas/intelligence.py` | Schema description update | Reflects single external provider. |
| `engine/generator/mock_synthesizer.py` | Mock cleanup | Removed mock `ollama` module interception. |
| `frontend/src/components/LLMConfigDrawer.tsx` | UI cleanup | Purged Ollama selection option; displays active Google Gemini provider. |

### New Test Suites
- `backend/tests/test_gemini_integration.py`: 9 comprehensive unit and integration tests verifying secret redaction, rate limiting, network error envelopes, markdown fence handling, deterministic-first priority, and offline honesty.

---

## 3. Configuration Flow & Secret Management

ASTRA enforces a strict one-way secret propagation hierarchy:

```
[.env / System Environment]
         │
         ▼
[app.core.config.Settings] (GEMINI_API_KEY, GEMINI_MODEL)
         │
         ├──────────────────────────────────────────┐
         ▼                                          ▼
[astra_backend container]                 [astra_celery container]
         │                                          │
         ▼                                          ▼
  GeminiProvider                             GeminiProvider
  (x-goog-api-key header)                    (x-goog-api-key header)
         │                                          │
         └───────────────────┬──────────────────────┘
                             ▼
                 [generativelanguage.googleapis.com]
```

### Security Guardrails
1. **Header-Based Authentication:** Requests use `headers = {"x-goog-api-key": self.api_key}` rather than URL query parameters (`?key=...`), preventing credentials from appearing in web proxy access logs, browser history, or exception URLs.
2. **Representation Redaction:** `GeminiProvider.__repr__` explicitly masks credentials:
   ```python
   def __repr__(self) -> str:
       key_status = "present" if self.is_configured else "missing"
       return f"<GeminiProvider(model='{self.model}', api_key={key_status})>"
   ```
3. **Container Isolation Verification:**
   - `GEMINI_API_KEY mapped to backend`: **True**
   - `GEMINI_MODEL on backend`: **gemini-1.5-flash**
   - `GEMINI_API_KEY mapped to celery`: **True**
   - `GEMINI_API_KEY exposed to frontend`: **False**
   - `GEMINI_API_KEY exposed to sandbox runner`: **False**

---

## 4. End-to-End Runtime Execution Path

The complete runtime repair lifecycle operates as follows:

```
1. Defect Registration / Failure Analysis Bridge
   │
2. POST /api/v1/repair/defects/{defect_id}/trigger
   │
   ├─► RepairEligibilityPolicy.evaluate()
   │     (Severity != CRITICAL, Not Security/Auth, Valid File Extension)
   │
   ├─► ASTPinpointer.pinpoint()
   │     (Extracts exact statement node & symbol tables)
   │
   ├─► Stage A: Deterministic Mutators (Priority 1)
   │     • NullSafetyGuardMutator (AttributeError, TypeError, ZeroDivisionError)
   │     • KeyErrorGuardMutator (KeyError)
   │     • BoundaryConditionMutator (Off-by-one, Index comparison)
   │     • HTTPExceptionWrapperMutator (Unhandled 500 / NoResultFound)
   │
   ├─► Stage B: Gemini Semantic Fallback (Priority 2, only if Stage A yields 0 valid diffs)
   │     • LLMSynthesizer -> GeminiProvider.generate_structured()
   │     • Validates output JSON schema against REPAIR_SCHEMA
   │
   ├─► PatchSanityResult = PatchValidator.validate()
   │     (Syntax parsing, Scope 1-3 enforcement, Anti-tampering check)
   │
   ├─► SandboxExecutor & ZeroObservedRegressionGate
   │     • Ephemeral worktree isolation
   │     • Defect test execution (must flip to PASS)
   │     • Regression test execution (0 regressions allowed)
   │     • Multi-factor ranking: Score = 0.35(Adequacy) + 0.35(Regression) + 0.15(Confidence) + 0.10(Minimality) - 0.05(Complexity)
   │
   ├─► Persist Genuine Results to Database
   │     • G2RepairJob (status: COMPLETED / FAILED)
   │     • G2RepairCandidate (genuine patch_diff, candidate_hash, ranking_score, status: VERIFIED / REJECTED)
   │     • G2RepairVerification (actual tests_total, tests_passed, duration_ms)
   │
   └─► Human Approval Gate (POST /api/v1/repair/candidates/{id}/authorize-pr)
         • Requires DEVELOPER or ADMIN role
         • Reads genuine database verification record
         • Dispatches real Git commit & PR via AutonomousPRDispatcher
```

---

## 5. Elimination of Mock/Fabricated Repair Logic

### Before (Deprecated Implementation)
```python
# DEPRECATED MOCK IN backend/app/api/v1/repair.py:
cand_diff = f"--- a/app/services/{defect.defect_key.lower()}.py\n..."
verification = G2RepairVerification(
    tests_total=18,
    tests_passed=18,
    tests_failed=0,
    ...
)
```
- **Flaws:** Bypassed AST analysis and `RepairJobService`, produced pre-baked diffs regardless of the actual defect, fabricated an arbitrary 18/18 test pass rate, and lacked real sandbox verification.

### After (Active Production Implementation)
```python
# ACTIVE GENUINE IMPLEMENTATION in backend/app/api/v1/repair.py:
synthesizer = LLMSynthesizer(provider=gemini_provider)
repair_service = RepairJobService(llm_synthesizer=synthesizer)

exec_result = await repair_service.execute_repair(
    repair_context=repair_context,
    original_source=original_source,
    repo_path=repo_path,
    defect_test_cmd=defect_test_cmd,
    regression_test_cmds=regression_test_cmds,
    severity=defect.severity,
)
```
- **Guarantees:**
  - Invokes real AST pinpointing and preconditioned mutators.
  - Passes diffs to `PatchValidator` and `SandboxExecutor`.
  - Runs real regression commands in ephemeral sandboxes.
  - Records real test metrics (`tests_total`, `tests_passed`, `duration_ms`).
  - Sets `status="FAILED"` truthfully if candidates do not survive the `ZeroObservedRegressionGate`.

---

## 6. Verification and Regression Test Evidence

### A. Dedicated Gemini & Repair Integration Suite (`backend/tests/test_gemini_integration.py`)
```text
tests/test_gemini_integration.py::test_gemini_configuration_defaults PASSED         [ 11%]
tests/test_gemini_integration.py::test_gemini_provider_secret_redaction PASSED     [ 22%]
tests/test_gemini_integration.py::test_factory_returns_gemini_provider PASSED     [ 33%]
tests/test_gemini_integration.py::test_gemini_missing_api_key_returns_graceful_envelope PASSED [ 44%]
tests/test_gemini_integration.py::test_gemini_strips_markdown_code_fences PASSED   [ 55%]
tests/test_gemini_integration.py::test_gemini_rate_limit_http_429 PASSED           [ 66%]
tests/test_gemini_integration.py::test_gemini_network_timeout PASSED               [ 77%]
tests/test_gemini_integration.py::test_deterministic_first_repair_does_not_invoke_gemini PASSED [ 88%]
tests/test_gemini_integration.py::test_offline_failure_honesty_when_deterministic_fails PASSED [100%]
============================== 9 passed in 0.44s ===============================
```

### B. Repair Security & Webhook Suites (`backend/tests/security/`)
```text
tests/security/test_repair_auth.py::test_repair_unauthenticated_fails PASSED       [  9%]
tests/security/test_repair_auth.py::test_repair_wrong_role_fails PASSED            [ 18%]
tests/security/test_repair_auth.py::test_repair_unassigned_developer_blocked PASSED [ 27%]
tests/security/test_repair_auth.py::test_repair_assigned_developer_succeeds PASSED [ 36%]
tests/security/test_repair_webhook.py::test_repair_webhook_missing_signature_rejected PASSED [ 45%]
tests/security/test_repair_webhook.py::test_repair_webhook_invalid_signature_rejected PASSED [ 54%]
tests/security/test_repair_webhook.py::test_repair_webhook_tampered_payload_rejected PASSED [ 63%]
tests/security/test_repair_webhook.py::test_repair_webhook_malformed_json_rejected PASSED [ 72%]
tests/security/test_repair_webhook.py::test_repair_webhook_missing_pr_number_rejected PASSED [ 81%]
tests/security/test_repair_webhook.py::test_repair_webhook_valid_signature_processes_and_closes_defect PASSED [ 90%]
tests/security/test_repair_webhook.py::test_repair_webhook_replay_handling_idempotent PASSED [100%]
============================= 11 passed in 4.13s ==============================
```

### C. Full Repository Regression Suite (`tests/` and `engine/tests/`)
```text
Platform: Linux (Docker container `astra_backend`, Python 3.11.17)
Result: 307 passed, 3 skipped, 23 collection warnings in 264.82s (0:04:24)
Failures: 0
Regressions: 0
```

---

## 7. Operational Guidance & Limitations

1. **Configuring Gemini:** To enable LLM semantic fallback, add your Gemini API key to `.env`:
   ```bash
   GEMINI_API_KEY=your_gemini_api_key_here
   GEMINI_MODEL=gemini-1.5-flash
   ```
2. **Offline Behavior:** If `GEMINI_API_KEY` is omitted or empty, ASTRA operates seamlessly in offline mode. Deterministic AST repair, test prioritization, and rule-based test generation remain fully functional. If an unpatchable defect is encountered offline, the system marks the job as `FAILED` with an explicit diagnostic reason.
3. **Rate Limits & Failures:** HTTP 429 and network errors return structured failure envelopes without leaking keys or throwing 500 errors to the client.
4. **Human Approval:** No patch is automatically pushed or merged into any Git branch without explicit developer or admin authorization via `/candidates/{id}/authorize-pr`.
