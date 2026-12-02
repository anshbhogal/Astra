# ASTRA — Developer Onboarding Guide

Welcome to **ASTRA** (Automated Software Testing & Remediation Architecture). 

If you are a new developer joining the ASTRA project, you have come to the right place. Even if you have never seen this codebase before, or are still building confidence with full-stack development, modern Python, or machine learning, this documentation is written specifically for you.

---

## 🎯 Purpose of This Documentation

The goal of this guide is to teach you **how ASTRA works from the ground up**. We explain every concept simply, avoid unexplained jargon, provide concrete real-world analogies, show exact file paths, and break down the code step by step.

By the end of this onboarding curriculum, you will be able to:
1. **Understand** what problem ASTRA solves and how its automated testing and repair pipeline works.
2. **Navigate** the codebase confidently without feeling overwhelmed.
3. **Run** the entire system locally using Docker and understand each running container.
4. **Trace** requests end-to-end from the React frontend, through FastAPI endpoints, into database models, background Celery workers, and ML/LLM services.
5. **Execute and debug** test suites with pytest.
6. **Make safe, high-quality contributions** to the project.

---

## 🗺️ Recommended Reading Order

Follow this ordered curriculum to build your knowledge progressively:

| # | Chapter | What You Will Learn | Primary Audience |
|---|---|---|---|
| 01 | [Introduction to ASTRA](01-introduction-to-astra.md) | What ASTRA is, why it was built, who uses it, and a simple end-to-end project walkthrough. | Everyone |
| 02 | [Technology Stack](02-technology-stack.md) | Every tool and library used (FastAPI, PostgreSQL, Celery, React, XGBoost, Gemini), explained in plain English. | Everyone |
| 03 | [Project Structure](03-project-structure.md) | Directory-by-directory and file-by-file roadmap of `backend/`, `engine/`, `frontend/`, `ml/`, and `sandbox_runner/`. | Developers |
| 04 | [System Architecture](04-system-architecture.md) | High-level system architecture, component communication, and clear Mermaid diagrams. | Developers |
| 05 | [Complete Workflows](05-complete-workflows.md) | Step-by-step technical execution flows for all 13 core ASTRA subsystems. | Developers |
| 06 | [Database Guide](06-database-guide.md) | PostgreSQL schemas, SQLAlchemy models (`domain.py`, `canonical.py`), Alembic migrations, and ER diagrams. | Backend / DB |
| 07 | [API Reference](07-api-reference.md) | Comprehensive reference for all 92 endpoints across 17 FastAPI routers with examples. | Backend / Frontend |
| 08 | [AI and Machine Learning](08-ai-and-machine-learning.md) | Deep-dive into deterministic rules vs. XGBoost test prioritization vs. Google Gemini LLM synthesis. | ML / Backend |
| 09 | [Authentication and RBAC](09-authentication-and-rbac.md) | JWT tokens, password hashing, and role permissions (ADMIN, DEVELOPER, TESTER, VIEWER). | Security / Backend |
| 10 | [Local Setup Guide](10-local-setup-guide.md) | Step-by-step guide to cloning, configuring `.env`, booting Docker, and accessing services. | Everyone |
| 11 | [Testing Guide](11-testing-guide.md) | How to run pytest, interpret results (307 passed, 3 skipped), and write new tests. | QA / Developers |
| 12 | [Debugging Guide](12-debugging-guide.md) | Practical troubleshooting recipes for database, Redis, Celery, Docker, and API errors. | Developers |
| 13 | [Code Navigation Examples](13-code-navigation-examples.md) | 10 concrete, line-by-line code tracing walkthroughs through real application files. | Developers |
| 14 | [Beginner Learning Roadmap](14-beginner-learning-roadmap.md) | 10 progressive learning stages with reading lists, checkpoints, and safe beginner exercises. | New Contributors |
| 15 | [Technical Glossary](15-technical-glossary.md) | Beginner-friendly definitions of 45+ terms (AST, ORM, Mutator, HMAC, APFD, etc.). | Reference |
| — | [Documentation Audit](DOCUMENTATION_AUDIT.md) | Forensic evidence audit recording inspected files, verified routes, and known limitations. | Reference / Reviewers |

---

## ⚡ Quick Orientation for Day One

If you want to get an immediate feel for the codebase right now:
* **The Web API** lives in [`backend/app/main.py`](file:///d:/Astra/backend/app/main.py).
* **The Core Testing & Repair Engine** lives in [`engine/`](file:///d:/Astra/engine/).
* **The Machine Learning Prioritizer** lives in [`ml/prioritization/prioritizer.py`](file:///d:/Astra/ml/prioritization/prioritizer.py).
* **The Web UI Dashboard** lives in [`frontend/src/App.tsx`](file:///d:/Astra/frontend/src/App.tsx).
* **The Container Definitions** live in [`docker-compose.yml`](file:///d:/Astra/docker-compose.yml).

Take your time, read through the chapters in order, and start your journey with [Chapter 1: Introduction to ASTRA](01-introduction-to-astra.md)!
