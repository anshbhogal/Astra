# 08 — AI and Machine Learning in ASTRA

Welcome to Chapter 8! In this chapter, we explore how ASTRA combines classical deterministic software engineering, predictive machine learning, and generative artificial intelligence.

Many modern tools slap the label "AI" on everything. ASTRA takes an engineering-first approach: **we only use AI where it genuinely adds value, and we rely on mathematical certainty everywhere else.**

---

## 1. The Three Pillars of Intelligence

To understand ASTRA, you must understand the distinction between its three intelligence layers:

```mermaid
graph TD
    subgraph Pillar1 ["Pillar 1: Deterministic Logic"]
        P1["Mathematical & Rule-Based<br>• Python AST parsing<br>• 4 Rule Mutators (Null, Key, Bounds, HTTP)<br>• Zero-Observed-Regression Gate<br>• 100% predictable, 0% hallucinations, 0 latency"]
    end

    subgraph Pillar2 ["Pillar 2: Predictive Machine Learning"]
        P2["Statistical & Pattern-Based (XGBoost)<br>• Learns from historical test runs<br>• Uses 7 mathematical features<br>• Predicts probability of test failure<br>• Reorders test queues (APFD optimization)"]
    end

    subgraph Pillar3 ["Pillar 3: Generative AI (Google Gemini)"]
        P3["Large Language Model (gemini-1.5-flash)<br>• Semantic reasoning over complex code<br>• Synthesizes multi-line bug patches<br>• Called only when deterministic rules fail<br>• Strictly validated by Pillar 1 before use"]
    end

    P1 -.->|"Falls back to"| P3
    P2 -->|"Optimizes queue for"| P1
```

| Dimension | Pillar 1: Deterministic Rules | Pillar 2: Predictive ML (XGBoost) | Pillar 3: Generative AI (Gemini) |
|---|---|---|---|
| **What It Does** | Statically parses code and applies exact code transformations. | Predicts which tests will fail based on execution history. | Reads complex code and synthesizes natural-language patches. |
| **Technology** | Python standard library `ast`, difflib. | `xgboost`, `scikit-learn`, `joblib`. | Google Gemini REST API via `httpx`. |
| **Speed** | Sub-millisecond ($< 2\text{ms}$). | Fast ($10 \dots 50\text{ms}$). | Network-dependent ($1 \dots 3\text{s}$). |
| **Determinism** | 100% identical every time. | 100% reproducible for given input features. | Probabilistic (temperature 0.1). |
| **Offline Capability** | Works completely offline. | Works completely offline with serialized model. | Requires external internet connection & API key. |

---

## 2. Machine Learning: XGBoost Test Prioritization

### The Problem It Solves
When a project has 500 tests, running all of them on every commit takes 30 minutes. If test #480 catches a bug, the developer waits 29 minutes to learn their code is broken.

### The Solution
ASTRA trains an **XGBoost Classifier** (`XGBClassifier`) to score every test based on how likely it is to fail on the current commit. By executing the tests in descending order of failure probability, ASTRA detects faults in the first 2 minutes!

### The 7 Historical Features
In [`ml/dataset/builder.py`](file:///d:/Astra/ml/dataset/builder.py) and [`ml/prioritization/prioritizer.py`](file:///d:/Astra/ml/prioritization/prioritizer.py), ASTRA extracts 7 numerical features for every test case:

1. `historical_failure_rate_prev`: Lifetime failure frequency ($\frac{\text{failures}}{\text{total executions}}$).
2. `recent_failure_rate_5runs`: Failure rate across the last 5 test runs (captures active regressions).
3. `transition_entropy_prev`: State transition volatility (detects flaky tests that flip between pass and fail).
4. `avg_latency_prev_ms`: Historical average execution time in milliseconds.
5. `latency_std_prev_ms`: Standard deviation of execution time (variance signal).
6. `category_severity_weight`: Severity weight of the endpoint under test (e.g., Auth = 1.0, Telemetry = 0.3).
7. `code_churn_score`: Number of recent lines modified in the source file covered by this test.

### Model Loading and Inference
* **Serialized Model Location:** Stored as compressed joblib files in [`ml/models/`](file:///d:/Astra/ml/models/) (e.g. `prioritizer_benchmark_suite_v1.0.joblib`).
* **Loading:** `TestPrioritizer.load_model(project_id)` deserializes the trained XGBoost model.
* **Inference:** `TestPrioritizer.predict_priority(test_features)` feeds the feature matrix into `model.predict_proba()` to obtain failure likelihoods.
* **Fallback Heuristic:** If no trained model artifact exists for a new project, ASTRA gracefully falls back to a deterministic heuristic weighting `historical_failure_rate` and `code_churn_score`.

### Evaluation Metric: APFD
ASTRA measures prioritization quality using **APFD (Average Percentage of Faults Detected)**:
$$\text{APFD} = 1 - \frac{\sum_{i=1}^{m} T_i}{n \times m} + \frac{1}{2n}$$
Where $n$ is total tests, $m$ is total faults, and $T_i$ is the position of the first test detecting fault $i$. A higher APFD score (e.g., $0.85$ vs. $0.50$ for random ordering) proves the ML model detects bugs significantly faster!

---

## 3. Generative AI: Google Gemini Integration

### Architectural Decision: Single External Provider
Under ASTRA's architecture, **Google Gemini is the sole external LLM provider**. All legacy multi-provider dead code and unmaintained local Ollama drivers have been completely purged from the codebase.

### Why Gemini is Used
ASTRA only calls Gemini for tasks that cannot be solved with deterministic logic:
1. **Semantic Bug Patching:** When an application crashes with a complex business logic flaw that simple null-guards or key-guards cannot solve, Gemini reads the code, the traceback, and the intent, and synthesizes a patch.
2. **Contextual Test Synthesis:** Generating realistic business test scenarios from free-form markdown requirements.

### Secret Isolation & Security Envelopes
In [`engine/intelligence/providers/gemini.py`](file:///d:/Astra/engine/intelligence/providers/gemini.py):
* **Header Authentication:** The API key is sent strictly via the **`x-goog-api-key`** HTTP header (`https://generativelanguage.googleapis.com/v1beta/models/{model}:generateContent`). The API key is **never appended to the URL query string**, preventing credential leakage in proxy access logs or error URLs.
* **Secret Redaction:** `repr(provider)` displays `api_key=present`. The raw key is never printed in logs, console output, or API responses.
* **Docker Isolation:** `GEMINI_API_KEY` is passed exclusively to `astra_backend` and `astra_celery`. It is intentionally omitted from `astra_frontend` and `astra_sandbox_runner`.

### Resilience and Error Handling
* **Missing API Key:** If `GEMINI_API_KEY` is not set, Gemini calls return a structured error envelope (`status="FAILED"`, reason: `"Gemini API Key missing"`). It **never crashes the web server** with an unhandled exception.
* **HTTP 429 Rate Limiting:** If Google's API quota is exhausted, ASTRA catches HTTP 429 and returns a clean rate-limit envelope.
* **60-Second Network Timeouts:** Wrapped in `httpx.TimeoutException` protection.
* **Markdown Code Fence Stripping:** LLMs often wrap JSON responses in ` ```json ... ``` `. ASTRA automatically detects and strips markdown fences before JSON deserialization.

### Offline Honesty Guarantee
If Gemini is unavailable or offline:
* Deterministic code analysis, AST parsing, boundary test generation, XGBoost prioritization, and deterministic repair mutators **continue working 100% normally**.
* If a complex repair requires Gemini and Gemini is offline, ASTRA reports an **honest failure** (`status="FAILED"`). It **never invents fake candidates** or fabricates test results!

### Verification Boundary Note
* All Gemini tests in the automated regression suite are verified using **mocked HTTP responses** (`unittest.mock.patch("httpx.AsyncClient.post")`).
* **No live authenticated request was sent to Google Gemini during automated testing**, and live external model inference remains documented as unverified in the test suite.

---

**Next Up:** In [Chapter 9: Authentication and RBAC](09-authentication-and-rbac.md), we explore user security, password hashing, and role permissions!
