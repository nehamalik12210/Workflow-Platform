# Architecture Document — Workflow Decision Platform

## Overview

The Workflow Decision Platform is a **configurable, rules-driven decision engine** that processes structured business requests through multi-stage evaluation pipelines. It is designed for extensibility, auditability, and resilience — with no external library dependencies.

---

## System Design

```
                     ┌──────────────────────────────────────┐
                     │         REST API Layer                │
                     │  (api/server.py — Python HTTPServer)  │
                     └─────────────────┬────────────────────┘
                                       │
                     ┌─────────────────▼────────────────────┐
                     │          Workflow Executor            │
                     │  Orchestrates stage sequencing,       │
                     │  retries, scoring, decisions          │
                     └──┬─────┬─────┬──────┬────────────────┘
                        │     │     │      │
          ┌─────────────▼─┐ ┌─▼──┐ ┌▼────────────┐ ┌─────────────┐
          │ Config Loader │ │Rules│ │State Manager│ │Audit Logger │
          │ (hot-reload)  │ │Eng. │ │ + History   │ │  (SQLite)   │
          └───────────────┘ └────┘ └─────────────┘ └─────────────┘
                                          │
                     ┌────────────────────▼────────────────────┐
                     │       External Dep Simulator             │
                     │  Credit Bureau | Fraud | Compliance      │
                     └─────────────────────────────────────────┘
```

---

## Core Components

### 1. Config Loader
Reads workflow JSON files. Hot-reloads on file mtime change — no restart needed. WorkflowConfig wraps raw dict with typed accessors.

**Trade-off:** File-based config is simple but single-node. Production would use DB storage with Redis pub-sub invalidation.

### 2. Rules Engine
Evaluates string conditions like `"credit_score >= 700"` against a context dict using Python `eval()` with a **restricted namespace** (no builtins, no imports). DotDict wraps nested dicts for `external.has_active_default` style access. Normalizes JSON booleans before eval.

**Security:** Sandbox blocks `__builtins__` and all Python internals.

**Trade-off:** String eval is flexible but harder to statically analyze. A full AST parser would be safer but 10x more code.

### 3. Workflow Executor
Orchestrates stages in `order` sequence:
1. Idempotency check → return cached result if duplicate
2. Input schema validation
3. Per stage: evaluate rules, handle external deps with retry, accumulate score
4. Final decision based on score thresholds
5. Persist result + emit audit events

Short-circuits immediately on mandatory rule failure. Exponential backoff: `delay * 2^(attempt-1)`.

### 4. State Manager
SQLite-backed with WAL mode. Three tables:
- `workflow_requests` — current state (idempotency UNIQUE constraint)
- `workflow_history` — every status change
- `audit_log` — every event (rule evaluated, retry, decision)

**Trade-off:** SQLite handles moderate concurrency. Production: PostgreSQL + pgBouncer.

### 5. External Dependency Simulator
Deterministic responses via `hashlib.md5(applicant_id)` — same ID always returns same result. Configurable failure rates. `force_fail/force_succeed` class attributes for test control. Drop-in replacement: swap each method with real HTTP call.

### 6. REST API
Pure `http.server.HTTPServer` — zero dependencies. Endpoints: submit, get, audit, explain, history, list, health, hot-reload. `/explain/{id}` generates human-readable decision trace with ASCII score bar.

---

## Data Flow

```
Request → Idempotency Check → Schema Validation
       → [Stage 1: Eligibility] mandatory rules → reject or continue
       → [Stage 2: Credit Bureau] external dep → retry → continue
       → [Stage 3: Scoring] accumulate score → early reject if floor
       → [Stage 4: Fraud Check] external dep → retry → continue
       → [Stage 5: Final Decision] score gate
       → APPROVED / REJECTED / MANUAL_REVIEW
       → Persist + Audit
```

---

## Configurability

| Change | How |
|---|---|
| Add a rule | Add to `stages[n].rules` in JSON |
| Change threshold | Edit `scoring.pass_threshold` |
| New stage | Add with next `order` value |
| Adjust retries | Edit `max_retries` on stage |
| New workflow | Create new JSON in `config/` |
| Hot-reload | `POST /workflows/reload/{id}` or just edit file |

---

## Trade-off Defence

| Decision | Why | Alternative |
|---|---|---|
| Pure Python stdlib | Zero dependencies, runs anywhere | FastAPI adds 15+ transitive deps |
| SQLite | Zero config, WAL for concurrency | PostgreSQL: needed at scale |
| String eval for rules | Max flexibility, non-technical rule authors | Custom AST: safer but 10x more code |
| File-based configs | Simple, version-controlled, hot-reloadable | DB-stored configs for distributed reload |
| Deterministic ext. sim | Reproducible tests without mocking | Pure random: flaky tests |
| SHA-256 idempotency | Content-based, cryptographically strong | UUID: doesn't detect same-payload duplicates |

---

## Scaling Path

| Concern | Current | Production |
|---|---|---|
| Throughput | ~50 req/s | PostgreSQL + asyncpg |
| Concurrency | Thread-per-request | asyncio + uvloop |
| External deps | Blocking | asyncio.gather() parallel stages |
| Config | File, single node | DB + Redis pub-sub |
| Observability | Print logs | structlog + Prometheus + OpenTelemetry |
| Deployment | Single process | Docker + Kubernetes HPA |
