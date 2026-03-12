# Workflow Decision Platform

A production-grade, configurable workflow decision engine built in **pure Python** (zero external dependencies). Processes structured requests through configurable multi-stage pipelines with rule evaluation, risk scoring, external dependency handling, idempotency, full audit trails, and a REST API.

---

## Features

| Capability | Implementation |
|---|---|
| **Configurable Workflows** | JSON-based definitions, hot-reload without restart |
| **Rules Engine** | Safe expression evaluator: comparisons, arithmetic, membership, None-handling |
| **Risk Scoring** | Weighted rule scoring with auto-approve/reject bands |
| **Idempotency** | SHA-256 key hashing, duplicate detection returns cached result |
| **Retry + Backoff** | Configurable retries with exponential backoff, escalation to manual review |
| **Audit Trail** | Every event logged to SQLite with timestamps and reasons |
| **State Management** | Lifecycle tracking, full status change history |
| **External Dependencies** | Simulated credit bureau, fraud detection, compliance APIs |
| **REST API** | Pure Python HTTP server, no framework needed |
| **Test Suite** | 30 tests across 7 test classes, all passing |

---

## Quick Start

```bash
# No installation needed — pure Python 3.8+
git clone <repo>
cd workflow-platform

# Run the demo (showcases all scenarios)
python3 scripts/demo.py

# Run the REST API server
python3 api/server.py

# Run the test suite
python3 tests/test_platform.py
```

---

## API Reference

### Submit a Workflow Request
```
POST /submit/{workflow_id}
Content-Type: application/json

{
  "applicant_id": "APP001",
  "full_name": "Priya Sharma",
  "age": 35,
  "annual_income": 1200000,
  "credit_score": 780,
  "loan_amount": 2000000,
  "loan_purpose": "home_purchase",
  "employment_status": "employed",
  "application_date": "2024-01-15",
  "collateral_value": 1500000,
  "existing_debt": 100000,
  "guarantor_present": false
}
```

**Response:**
```json
{
  "request_id": "uuid",
  "status": "approved",
  "decision": "auto_approved",
  "decision_reason": "Score 95.0/170 exceeds auto-approve threshold (80)",
  "scoring": {
    "total_score": 95.0,
    "max_possible_score": 170.0,
    "score_percentage": 55.88,
    "scoring_band": "fair",
    "contributing_rules": [...]
  },
  "stage_results": [...],
  "total_duration_ms": 310.2
}
```

### Other Endpoints

| Method | Endpoint | Description |
|---|---|---|
| GET | `/health` | Health check |
| GET | `/workflows` | List all configured workflows |
| GET | `/requests/{id}` | Get request result |
| GET | `/audit/{id}` | Full audit trail |
| GET | `/explain/{id}` | Human-readable decision explanation |
| GET | `/history/{id}` | Status change history |
| GET | `/requests?workflow_id=X&status=Y` | List/filter requests |
| POST | `/workflows/reload/{id}` | Hot-reload a workflow config |

---

## Example: Decision Explanation

```
GET /explain/{request_id}
```

```
=== DECISION EXPLANATION for Request abc123 ===
Workflow : Loan Approval Workflow
Decision : AUTO_APPROVED
Status   : APPROVED
Reason   : Score 95.0/170 exceeds auto-approve threshold (80)

--- SCORING SUMMARY ---
Total Score     : 95.0/170.0
Score %         : 55.88%
Band            : FAIR
Pass Threshold  : 60
Auto-Approve At : 80

Contributing Rules:
  ✓ Excellent Credit Score (+25 pts)
  ✓ Very High Income (+20 pts)
  ✓ Excellent Debt-to-Income Ratio (+20 pts)
  ✓ Collateral Present (+10 pts)
  ✓ Guarantor Present (+8 pts)
  ✓ Low Existing Debt (+7 pts)
  ✓ Stable Employment Type (+5 pts)

--- STAGE TRACE ---
[1] ✓ Basic Eligibility Check (rules_evaluation)
    Status: PASSED | Duration: 2.1ms | Retries: 0
      ✓ Minimum Age Requirement [MANDATORY]
      ✓ Maximum Age Requirement [MANDATORY]
      ✓ Employment Status Check [MANDATORY]
      ✓ Minimum Income Threshold [MANDATORY]
...
```

---

## Adding a New Workflow

1. Create `config/my_workflow.json` with the workflow definition
2. The platform **hot-reloads** it automatically (no restart needed)
3. Start submitting to `POST /submit/my_workflow_id`

### Workflow Config Structure
```json
{
  "workflow_id": "my_workflow_v1",
  "name": "My Workflow",
  "idempotency_key_fields": ["applicant_id", "application_date"],
  "scoring": {
    "enabled": true,
    "pass_threshold": 60,
    "auto_approve_threshold": 80,
    "auto_reject_threshold": 30
  },
  "stages": [
    {
      "stage_id": "eligibility",
      "name": "Eligibility Check",
      "type": "rules_evaluation",
      "order": 1,
      "on_failure": "reject",
      "rules": [
        {
          "rule_id": "min_age",
          "name": "Minimum Age",
          "condition": "age >= 18",
          "mandatory": true,
          "score_impact": 0,
          "rejection_reason": "Must be 18 or older"
        }
      ]
    }
  ]
}
```

### Rule Condition Syntax
```
age >= 21
credit_score >= 700 and credit_score < 800
employment_status in ['employed', 'self_employed']
(loan_amount / annual_income) <= 2.0
collateral_value is not None and collateral_value >= 500000
external.has_active_default == false
scoring.total_score >= 60
```

---

## Stage Types

| Type | Description |
|---|---|
| `rules_evaluation` | Evaluates rules locally; mandatory failures → reject |
| `scoring` | Accumulates score from non-mandatory rules |
| `external_dependency` | Calls an external service; supports retry + escalation |
| `decision` | Final gate that checks accumulated score/conditions |

---

## Project Structure

```
workflow-platform/
├── config/                     # Workflow JSON definitions
│   ├── loan_approval.json      # Loan approval workflow
│   └── vendor_approval.json    # Vendor approval workflow
├── core/
│   ├── config_loader.py        # JSON config loader with hot-reload
│   ├── rules_engine.py         # Safe expression evaluator + DotDict
│   ├── external_deps.py        # External API simulator (credit, fraud, compliance)
│   ├── state_manager.py        # SQLite-backed state + audit logger
│   └── workflow_executor.py    # Stage orchestrator (main engine)
├── models/
│   └── models.py               # All dataclasses and enums
├── api/
│   └── server.py               # Pure Python REST API server
├── tests/
│   └── test_platform.py        # 30 tests across 7 test classes
├── scripts/
│   └── demo.py                 # Live demo with 6 scenarios
└── README.md
```

---

## Test Coverage

```
TestSchemaValidation      — missing fields, wrong types, valid schema
TestMandatoryRules        — age, income, employment rejections; pipeline short-circuit
TestIdempotency           — duplicate detection, no reprocessing, different payloads
TestRetryLogic            — external failure triggers retry, audit records attempts  
TestScoring               — high-score approval, scoring summary, contributing rules
TestAuditTrail            — trail creation, event types, rule evaluations
TestStateManagement       — persistence, history, list/filter requests
TestRulesEngine           — comparisons, membership, arithmetic, None handling
TestConfigHotReload       — config loading, multiple workflows, stage ordering
```

Run: `python3 tests/test_platform.py`

---

## Scaling Considerations

- **Horizontal scaling**: Replace SQLite with PostgreSQL; use Redis for idempotency cache
- **Async execution**: Convert to asyncio for non-blocking external dependency calls
- **Queue-based**: Route submissions through Kafka/RabbitMQ for high-throughput
- **Config storage**: Move workflow configs to a database for distributed hot-reload
- **Observability**: Add structured logging (structlog), metrics (Prometheus), tracing (OpenTelemetry)
- **Auth**: Add API key / JWT middleware to the HTTP server
