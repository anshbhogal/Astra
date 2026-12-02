# ASTRA — Final-Year Project Completion & Feature Audit Inventory

**Document Type:** Single Source of Truth — Project Inventory & Verification Tracking  
**Target Milestone:** B.Tech CSE Final-Year University Evaluation  
**Status:** Feature Freeze Active — Ground-Truth Codebase Audit (November 2026)  
**Baseline Test Suite:** **298 Passed, 3 Skipped, 0 Failed** (Canonical Docker Environment: `astra_backend`)

---

## 1. Executive Summary & Policy Adoption

Per the **Final-Year Project Completion Strategy**, ASTRA is operating under a strict **Feature Freeze Policy**:
- **Objective:** Final-year B.Tech CSE evaluation and demonstrating practical software engineering + AI/ML competence.
- **Development Principle:** **Completion over expansion. Integration over additional modules. Measured intelligence over superficial AI features. Reliability over feature count. Demonstrable results over architectural promises.**
- **No Scope Bloat:** No new major modules (no general-purpose task management, release planning, or multi-tenant enterprise expansions). No new LLM provider integrations unless required for existing capabilities. Focus strictly on stabilizing, integrating, and evaluating the core automated testing and AI/ML engine.

---

## 2. Module-by-Module Audit Inventory

Each module is classified according to the 5 standard statuses:
`COMPLETE` | `PARTIAL` | `BROKEN` | `MISSING` | `NEEDS VALIDATION`

---

### Module 1: Authentication & Role-Based Access Control (RBAC)
- **Status:** `COMPLETE`
- **Source Files:**
  - Backend: [`backend/app/services/auth_service.py`](file:///d:/Astra/backend/app/services/auth_service.py), [`backend/app/core/security.py`](file:///d:/Astra/backend/app/core/security.py), [`backend/app/core/permissions.py`](file:///d:/Astra/backend/app/core/permissions.py)
  - Tests: [`backend/tests/security/test_auth_backdoor.py`](file:///d:/Astra/backend/tests/security/test_auth_backdoor.py), [`backend/tests/test_rbac_admin_flow.py`](file:///d:/Astra/backend/tests/test_rbac_admin_flow.py)
  - Frontend: [`frontend/src/pages/Login.tsx`](file:///d:/Astra/frontend/src/pages/Login.tsx), [`frontend/src/pages/AdminDashboard.tsx`](file:///d:/Astra/frontend/src/pages/AdminDashboard.tsx)
- **Current State:**
  - Password verification uses Argon2/bcrypt hashes.
  - Hardcoded password bypass (`Admin123!`/`Password123!`) and approval email bypass (`admin@astra.local`) eliminated.
  - Strict role hierarchy (`ADMIN`, `DEVELOPER`, `TESTER`, `VIEWER`) enforced via `require_roles()` and `get_project_or_403()`.
  - Admin approval required for all non-admin accounts.
- **Remaining Polish (P3):**
  - Conditionally gate quick test preset buttons on `Login.tsx` with a development flag (`VITE_DEV_MODE`).

---

### Module 2: Project Management & Tenant Scoping
- **Status:** `COMPLETE`
- **Source Files:**
  - Backend: [`backend/app/api/v1/projects.py`](file:///d:/Astra/backend/app/api/v1/projects.py), [`backend/app/models/domain.py`](file:///d:/Astra/backend/app/models/domain.py)
  - Tests: [`backend/tests/test_projects.py`](file:///d:/Astra/backend/tests/test_projects.py)
  - Frontend: [`frontend/src/pages/ProjectsList.tsx`](file:///d:/Astra/frontend/src/pages/ProjectsList.tsx), [`frontend/src/pages/ProjectDetail.tsx`](file:///d:/Astra/frontend/src/pages/ProjectDetail.tsx)
- **Current State:**
  - CRUD operations for projects, team member assignment (`ProjectMember`), and role mapping.
  - Multi-tenant boundary enforced through `get_project_or_403()`. Soft-delete migration (`0018_soft_deletes.py`) prevents accidental data wipe.

---

### Module 3: Repository Analysis & Project Knowledge Graph (PKG)
- **Status:** `COMPLETE` (Python-Focused) / `PARTIAL` (Polyglot Claims)
- **Source Files:**
  - Engine: [`engine/analyzer/repo_cloner.py`](file:///d:/Astra/engine/analyzer/repo_cloner.py), [`engine/analyzer/file_scanner.py`](file:///d:/Astra/engine/analyzer/file_scanner.py), [`engine/analyzer/parsers/python_ast.py`](file:///d:/Astra/engine/analyzer/parsers/python_ast.py), [`engine/analyzer/function_extractor.py`](file:///d:/Astra/engine/analyzer/function_extractor.py), [`engine/analyzer/endpoint_extractor.py`](file:///d:/Astra/engine/analyzer/endpoint_extractor.py), [`engine/analyzer/knowledge_graph.py`](file:///d:/Astra/engine/analyzer/knowledge_graph.py)
  - Backend Tasks: [`backend/app/tasks/analyzer_tasks.py`](file:///d:/Astra/backend/app/tasks/analyzer_tasks.py)
  - Tests: [`engine/tests/test_phase2_analyzer.py`](file:///d:/Astra/engine/tests/test_phase2_analyzer.py)
- **Current State:**
  - Python AST parser extracts functions, classes, decorators, routes, docstrings, parameters, type annotations, and call relationships.
  - Builds in-memory networkx/dict graph connecting files, endpoints, functions, and models.
  - Polyglot claims (JS/TS/Java/C++) are stubs or unimplemented.
- **Feature Freeze Resolution:**
  - Honestly scope documentation and presentation to **Python Web Applications** (FastAPI, Flask, Django).
  - Do not introduce full Tree-Sitter parsers for C++/Java; celebrate depth in Python AST structural analysis.

---

### Module 4: Automated Test Generation (Synthesizer & Contracts)
- **Status:** `COMPLETE`
- **Source Files:**
  - Engine: [`engine/generator/unit_test_synthesizer.py`](file:///d:/Astra/engine/generator/unit_test_synthesizer.py), [`engine/generator/models.py`](file:///d:/Astra/engine/generator/models.py), [`engine/generator/prioritizer.py`](file:///d:/Astra/engine/generator/prioritizer.py)
  - Tests: [`engine/tests/test_phase4_generator.py`](file:///d:/Astra/engine/tests/test_phase4_generator.py), [`backend/tests/test_generation.py`](file:///d:/Astra/backend/tests/test_generation.py)
- **Current State:**
  - `UnitTestSynthesizer` generates honest, type-grounded pytest assertions (happy path, boundary conditions, zero-division, empty inputs).
  - Tautological assertions (`assert res is not None or True`) and hardcoded repository names (`lecture_rag`) have been completely eliminated.
  - Deterministic priority queue caps scenarios to configured budgets.

---

### Module 5: Automated Test Execution & Docker Sandbox (P0.5)
- **Status:** `COMPLETE`
- **Source Files:**
  - Backend: [`backend/app/services/sandbox_server_service.py`](file:///d:/Astra/backend/app/services/sandbox_server_service.py), [`backend/app/api/v1/execution.py`](file:///d:/Astra/backend/app/api/v1/execution.py)
  - Engine: [`engine/execution/sandbox_client.py`](file:///d:/Astra/engine/execution/sandbox_client.py), [`engine/execution/httpx_runner.py`](file:///d:/Astra/engine/execution/httpx_runner.py)
  - Runner Container: [`sandbox_runner/main.py`](file:///d:/Astra/sandbox_runner/main.py)
  - Tests: [`backend/tests/security/test_containerized_sandbox_lifecycle.py`](file:///d:/Astra/backend/tests/security/test_containerized_sandbox_lifecycle.py) (10/10 passed)
- **Current State:**
  - Zero host-side `subprocess.Popen` execution.
  - Spawns isolated, ephemeral mock containers under `UID 10001:10001` with `read_only=True`, `cap_drop=["ALL"]`, `no-new-privileges:true`, and resource limits (512MB RAM, 64 PIDs, 1.0 CPU).
  - Automated timeout reap and failure cleanup operational.

---

### Module 6: Defect & Issue Management
- **Status:** `COMPLETE`
- **Source Files:**
  - Backend: [`backend/app/api/v1/failure_analysis.py`](file:///d:/Astra/backend/app/api/v1/failure_analysis.py), [`backend/app/models/domain.py`](file:///d:/Astra/backend/app/models/domain.py), [`backend/app/models/canonical.py`](file:///d:/Astra/backend/app/models/canonical.py)
  - Frontend: [`frontend/src/pages/DefectDashboard.tsx`](file:///d:/Astra/frontend/src/pages/DefectDashboard.tsx)
- **Current State:**
  - Failed test assertions automatically generate structured defect records with error stack traces, failing files/lines, fingerprints, severity, and category.
  - Bridge logic (`_get_or_sync_defect`) connects `FailureAnalysisModel` (Gen-1) to `G2Defect` (Gen-2), allowing seamless APR handoff.

---

### Module 7: Automated Program Repair (APR) & PR Dispatch
- **Status:** `COMPLETE`
- **Source Files:**
  - Backend: [`backend/app/api/v1/repair.py`](file:///d:/Astra/backend/app/api/v1/repair.py)
  - Engine: [`engine/repair/pr_dispatcher.py`](file:///d:/Astra/engine/repair/pr_dispatcher.py), [`engine/repair/safety_validator.py`](file:///d:/Astra/engine/repair/safety_validator.py)
  - Tests: [`backend/tests/security/test_repair_webhook.py`](file:///d:/Astra/backend/tests/security/test_repair_webhook.py), [`backend/tests/security/test_repair_auth.py`](file:///d:/Astra/backend/tests/security/test_repair_auth.py), [`backend/tests/test_defect_apr_bridge.py`](file:///d:/Astra/backend/tests/test_defect_apr_bridge.py), [`backend/tests/test_phase12_apr_api.py`](file:///d:/Astra/backend/tests/test_phase12_apr_api.py), [`engine/tests/test_automated_program_repair.py`](file:///d:/Astra/engine/tests/test_automated_program_repair.py)
  - Frontend: [`frontend/src/components/RootCauseInspectorModal.tsx`](file:///d:/Astra/frontend/src/components/RootCauseInspectorModal.tsx)
- **Current State:**
  - Dual Schema Bridge (`_get_or_sync_defect`) connects `FailureAnalysisModel` (Gen-1) to `G2Defect` (Gen-2), allowing defects discovered during testing to immediately trigger program repair.
  - Generates ranked, deterministic candidate patches (e.g. `NULL_SAFETY_GUARD_MUTATOR`, `KEY_ERROR_GUARD_MUTATOR`) evaluated through a Zero-Observed-Regression Gate.
  - Autonomous PR Dispatcher produces authentic git commit SHAs with fallback to local commits when GitHub credentials are not supplied, avoiding simulated fake PRs.
  - Closed-loop post-merge webhook verifies `X-Hub-Signature-256` HMAC-SHA256 signatures before closing defects.
  - Frontend APR Inspector in `RootCauseInspectorModal.tsx` provides one-click candidate synthesis, zero-regression proof inspection, and PR dispatch authorization.

---

### Module 8: Failure & Root Cause Analysis (RCA) — AI Assistant
- **Status:** `COMPLETE` (Deterministic) / `VERIFIED` (Diagnostic Pipeline)
- **Source Files:**
  - Backend: [`backend/app/services/analysis_service.py`](file:///d:/Astra/backend/app/services/analysis_service.py), [`backend/app/api/v1/failure_analysis.py`](file:///d:/Astra/backend/app/api/v1/failure_analysis.py)
  - Engine: [`engine/intelligence/providers/gemini.py`](file:///d:/Astra/engine/intelligence/providers/gemini.py), [`engine/intelligence/providers/ollama.py`](file:///d:/Astra/engine/intelligence/providers/ollama.py)
  - Frontend: [`frontend/src/pages/TestRunDetail.tsx`](file:///d:/Astra/frontend/src/pages/TestRunDetail.tsx), [`frontend/src/components/RootCauseInspectorModal.tsx`](file:///d:/Astra/frontend/src/components/RootCauseInspectorModal.tsx)
- **Current State:**
  - Stack traces parsed into normalized error messages, failing symbols, and category classifications (e.g. ASSERTION_FAILURE, HTTP_4XX, TIMEOUT).
  - Diagnostic detail endpoint (`GET /projects/{project_id}/defects/{defect_id}`) serves full fault locations, hypotheses, and structural diffs.
  - Collaboration thread enables Testers and Developers to exchange triage notes and synchronize remediation statuses between `FailureAnalysisModel` and `G2Defect`.

---

### Module 9: Machine Learning Test Prioritization (P2 AI Core)
- **Status:** `COMPLETE & FROZEN (v2.0-validated-audit)`
- **Source Files:**
  - ML Modules: [`ml/prioritization/prioritizer.py`](file:///d:/Astra/ml/prioritization/prioritizer.py), [`ml/prioritization/baseline.py`](file:///d:/Astra/ml/prioritization/baseline.py), [`ml/common/metrics.py`](file:///d:/Astra/ml/common/metrics.py), [`ml/features/feature_extractor.py`](file:///d:/Astra/ml/features/feature_extractor.py), [`ml/prioritization/benchmark_simulator.py`](file:///d:/Astra/ml/prioritization/benchmark_simulator.py), [`ml/prioritization/evaluator.py`](file:///d:/Astra/ml/prioritization/evaluator.py)
  - Benchmark Data & Charts: `ml/benchmark_data/v2_validated/evaluation_results.json`, `ml/benchmark_data/v2_validated/cycle_comparison.csv`, `ml/benchmark_data/v2_validated/validation_tuning_results.csv`, `ml/benchmark_data/v2_validated/prioritization_evaluation_results.svg`
  - Model Weights: `ml/models/v2_validated/prioritizer_benchmark_suite_validated_v2.0.joblib`
  - Tests: [`engine/tests/test_prioritization_ml.py`](file:///d:/Astra/engine/tests/test_prioritization_ml.py) (6/6 passed)
- **Validation Findings (50 Sequential Commits, 4 Microservices, Cycles 41–50 Held-Out Test Set):**
  - **APFD:** Random (10 seeds): $0.4969 \pm 0.0420$ | Heuristic: $0.8395 \pm 0.1475$ | **ASTRA XGBoost: $0.9071 \pm 0.0738$** ($+41.02\%$ vs Random, $+6.76\%$ vs Heuristic).
  - **Statistical Significance ($N = 10$):** Paired $t$-test: $t = 2.4524, p = 0.0366$ ($p < 0.05$); Wilcoxon: $W = 3.0, p = 0.0391$ ($p < 0.05$); Cohen's $d_z = 0.7755$ (medium-to-large effect size).
  - **Simulated Execution Cost:** Random: $3213.4$ ms | Heuristic: $1706.2$ ms | **ASTRA XGBoost: $1150.8$ ms** ($32.5\%$ lower simulated cumulative execution cost to detect all benchmark faults).
  - **NDCG@10:** Heuristic: $0.5705 \pm 0.2807$ | **ASTRA XGBoost: $0.6492 \pm 0.1611$** ($+13.8\%$ relative improvement, lower variance).
  - **Constrained Budget (25% Time):** XGBoost detects $87.2\%$ of faults vs Heuristic $85.5\%$ vs Random $26.2\%$.
  - **Model Selection & Temporal Isolation:** Evaluated 5 candidate configurations across Validation Cycles 31–40; selected `cfg_shallow` (`max_depth=3, n_estimators=60, lr=0.08, subsample=0.8`). Verified temporal feature isolation via bitwise mutation test `test_feature_extractor_temporal_isolation`.
  - **Distinct Fault APFD:** Penalized distinct-fault APFD ($TF_i = n + 1$) evaluated against ground-truth injected bugs ($m = |F|$). All academic qualifications and simulation boundaries formally documented in `P2_EVALUATION_REPORT.md`.

---

### Module 10: Regression Testing & Selective Execution
- **Status:** `COMPLETE`
- **Source Files:**
  - Engine: [`engine/regression/selective_selector.py`](file:///d:/Astra/engine/regression/selective_selector.py), [`engine/regression/impact_analyzer.py`](file:///d:/Astra/engine/regression/impact_analyzer.py)
  - Backend: [`backend/app/api/v1/regression.py`](file:///d:/Astra/backend/app/api/v1/regression.py)
  - Tests: [`backend/tests/test_phase8_regression.py`](file:///d:/Astra/backend/tests/test_phase8_regression.py)
- **Current State:**
  - Analyzes git commit diffs (changed files, modified functions).
  - Traverses the PKG call graph to identify impacted tests.
  - Selects only the subset of test cases affected by code churn, reducing regression execution time.

---

### Module 11: GitHub & CI/CD Integration
- **Status:** `COMPLETE`
- **Source Files:**
  - Backend: [`backend/app/api/v1/webhooks.py`](file:///d:/Astra/backend/app/api/v1/webhooks.py), [`backend/app/api/v1/cicd.py`](file:///d:/Astra/backend/app/api/v1/cicd.py)
  - Engine: [`engine/cicd/hmac_validator.py`](file:///d:/Astra/engine/cicd/hmac_validator.py)
  - Tests: [`backend/tests/security/test_repair_webhook.py`](file:///d:/Astra/backend/tests/security/test_repair_webhook.py)
- **Current State:**
  - GitHub push, pull request, and PR-merged webhooks authenticated via HMAC-SHA256 (`X-Hub-Signature-256`).
  - Automated trigger of static analysis and regression runs upon PR events.

---

### Module 12: Analytics, Benchmarks & Reporting
- **Status:** `COMPLETE`
- **Source Files:**
  - Backend: [`backend/app/api/v1/analytics.py`](file:///d:/Astra/backend/app/api/v1/analytics.py), [`backend/app/api/v1/benchmarks.py`](file:///d:/Astra/backend/app/api/v1/benchmarks.py)
  - Engine: [`engine/reporting/pdf_report_generator.py`](file:///d:/Astra/engine/reporting/pdf_report_generator.py), [`engine/evaluation/benchmark_runner.py`](file:///d:/Astra/engine/evaluation/benchmark_runner.py)
  - Frontend: [`frontend/src/pages/AnalyticsDashboard.tsx`](file:///d:/Astra/frontend/src/pages/AnalyticsDashboard.tsx), [`frontend/src/pages/BenchmarkEvaluationPage.tsx`](file:///d:/Astra/frontend/src/pages/BenchmarkEvaluationPage.tsx)
- **Current State:**
  - Quality score computation (pass rate, defect density, flakiness, coverage).
  - PDF executive report generation with SHA-256 integrity checksum.
  - Benchmark evaluation dashboard visualizing comparative metrics across ablation configurations.

---

### Module 13: Code Studio (Embedded IDE)
- **Status:** `PARTIAL` / `NEEDS POLISH`
- **Source Files:**
  - Backend: [`backend/app/api/v1/code_editor.py`](file:///d:/Astra/backend/app/api/v1/code_editor.py)
  - Frontend: [`frontend/src/pages/CodeStudio.tsx`](file:///d:/Astra/frontend/src/pages/CodeStudio.tsx)
  - Tests: [`backend/tests/test_code_editor.py`](file:///d:/Astra/backend/tests/test_code_editor.py)
- **Identified Shortcomings:**
  - Path traversal is guarded, but direct file edits do not trigger automatic git commit or branch checkout.
  - "Run Tests" in Code Studio runs synchronously; needs clear timeout/progress feedback in the UI.
- **Feature Freeze Resolution:**
  - Do not attempt to implement a full Language Server Protocol (LSP) or interactive PTY WebSocket.
  - Keep Monaco Editor as a reliable code inspection, quick-patching, and test-triggering workspace.

---

## 3. Dedicated AI/ML Workstream: "Astra's AI assistant"

Because AI/ML is the user's primary career direction, this workstream is the technical highlight of the university evaluation.

```
                  ┌──────────────────────────────────────────────┐
                  │            Astra's AI assistant              │
                  └──────────────────────┬───────────────────────┘
                                         │
       ┌──────────────────┬──────────────┴─────┬──────────────────┐
       ▼                  ▼                    ▼                  ▼
┌──────────────┐   ┌──────────────┐     ┌──────────────┐   ┌──────────────┐
│Deterministic │   │Machine       │     │LLM-Based     │   │Empirical     │
│Intelligence  │   │Learning (ML) │     │Intelligence  │   │Evaluation    │
├──────────────┤   ├──────────────┤     ├──────────────┤   ├──────────────┤
│• Python AST  │   │• XGBoost     │     │• Gemini 2.5  │   │• APFD Score  │
│• Call Graphs │   │  Classifier  │     │• Ollama      │   │• NDCG@K      │
│• Route Map   │   │• Heuristic   │     │• Root Cause  │   │• Baseline    │
│• PKG Graph   │   │  Baseline    │     │  Analysis    │   │  Comparison  │
│• Contracts   │   │• Fault Risk  │     │• Patch Plan  │   │• Ablation    │
└──────────────┘   └──────────────┘     └──────────────┘   └──────────────┘
```

### AI/ML Evaluation Plan:
1. **Machine Learning Model:** XGBoost Classifier trained on test execution features (`historical_failure_rate_prev`, `recent_failure_rate_5runs`, `category_severity_weight`, `code_churn_score`, `avg_latency_prev_ms`).
2. **Objective:** Predict test failure probability to optimize test execution order under constrained time budgets.
3. **Evaluation Metric:** **APFD (Average Percentage of Faults Detected)**:
   $$\text{APFD} = 1 - \frac{\sum_{i=1}^{m} TF_i}{n \times m} + \frac{1}{2n}$$
   *(where $n$ is total tests, $m$ is detected faults, and $TF_i$ is position of first test exposing fault $i$).*
4. **Target Demonstrable Comparison:**
   - Random Order: $\approx 0.50$ APFD
   - Heuristic Baseline: $\approx 0.70$ APFD
   - ASTRA XGBoost Prioritizer: $\ge 0.85$ APFD

---

## 4. Target 14-Step End-to-End Demonstration Script

| Step | Action | Persona | Demonstrable Capability |
| :---: | :--- | :--- | :--- |
| **1** | System Login & RBAC Verification | Admin (`admin@astra.local`) | Secure JWT auth, admin overview, user approval governance |
| **2** | Project Creation & Team Assignment | Admin | Tenant creation, assigning Developer and Tester roles |
| **3** | Repository Connection & Analysis | Developer (`developer@astra.local`) | Connecting GitHub repo (`email_smtp` or benchmark app) |
| **4** | Deterministic AST Analysis & PKG Extraction | Developer | Python AST parsing, endpoint extraction, call graph visualization |
| **5** | Synthetic Test Generation | Developer / Tester | Generating type-grounded contract unit tests and boundary probes |
| **6** | Test Review & Prioritization Trigger | Tester (`tester@astra.local`) | XGBoost failure prediction ranking tests by risk |
| **7** | Containerized Sandbox Execution | Tester | Spawning ephemeral Docker container (`UID 10001`), live test run |
| **8** | Result Ingestion & Pass/Fail Capture | System | Capturing assertion outcomes, latency, execution telemetry |
| **9** | Failure Attribution & Defect Creation | System | Automated triage: error message, stack trace, defect fingerprint |
| **10** | LLM Root-Cause Analysis (Astra Assistant) | Developer | Gemini/Ollama context explanation of the failure mechanism |
| **11** | Code Studio Inspection & Fix Verification | Developer | Inspecting failing code in Monaco IDE, reviewing suggested fix |
| **12** | Defect Remediation & Retest | Developer / Tester | Retesting fixed endpoint in sandbox, verifying passing status |
| **13** | Regression Selection Verification | System | Impact analyzer runs only tests affected by the fix |
| **14** | Executive Quality Audit & PDF Report | Admin | Final quality scorecard, pass rate trends, exportable signed PDF |

---

## 5. Execution Roadmap (P1 → P4)

- **Phase P0 (Completed):** Foundation stabilization, containerized sandbox lifecycle, webhook HMAC security, auth backdoor elimination. Test baseline: 295 passed, 3 skipped, 0 failed.
- **Phase P1 (Next):** Module integration polish (closing any remaining gaps between Defect triage, APR bridging, and Code Studio retesting).
- **Phase P2:** AI/ML experimental evaluation and benchmark validation (running the XGBoost prioritizer against test datasets and generating verifiable APFD figures).
- **Phase P3:** Frontend/UX end-to-end verification (verifying that every step of the 14-step demo can be driven seamlessly through the browser).
- **Phase P4:** Technical documentation package (ER diagrams, system architecture diagrams, UML diagrams, AI/ML methodology chapter, project defense preparation).
