"""
demo.py - Interactive demo of the Workflow Decision Platform.
Showcases: happy path, rejection, scoring, duplicate, retry, explanation.
"""

import sys, os, json, time

sys.path.insert(0, os.path.dirname(os.path.dirname(__file__)))

from core.config_loader import ConfigLoader
from core.state_manager import StateManager, AuditLogger, init_db
from core.workflow_executor import WorkflowExecutor
from core.external_deps import ExternalDependencySimulator
from models.models import WorkflowRequest, WorkflowStatus

CONFIG_DIR = os.path.join(os.path.dirname(os.path.dirname(__file__)), "config")

init_db("demo.db")
sm = StateManager()
al = AuditLogger()
executor = WorkflowExecutor(sm, al)
loader = ConfigLoader(CONFIG_DIR)
config = loader.get("loan_approval_v1")

# PRIYA2024: fraud=1 (low risk), no credit default — ideal demo applicant
GOOD_ID = "PRIYA2024"

ExternalDependencySimulator.force_succeed = {
    "credit_bureau_api": True,
    "fraud_detection_api": True,
}

DIVIDER = "\n" + "═" * 65


def get_stage_attr(sr, key, default=""):
    if hasattr(sr, key):
        return getattr(sr, key)
    if isinstance(sr, dict):
        return sr.get(key, default)
    return default


def print_result(label, result, show_scoring=True):
    print(f"\n{'─'*65}")
    print(f"  {label}")
    print(f"{'─'*65}")
    status_val = result.status.value if hasattr(result.status, 'value') else str(result.status)
    decision_icon = {"approved": "✅", "rejected": "❌", "manual_review": "🔍"}.get(status_val, "⚠️")
    decision_val = result.decision.value if hasattr(result.decision, 'value') else str(result.decision)
    print(f"  Status   : {decision_icon} {status_val.upper()}")
    print(f"  Decision : {decision_val}")
    print(f"  Reason   : {result.decision_reason}")
    print(f"  Duration : {result.total_duration_ms:.1f} ms")
    if result.is_duplicate:
        print(f"  ♻️  DUPLICATE — original: {result.original_request_id}")
    if show_scoring and result.scoring:
        s = result.scoring
        if isinstance(s, dict):
            score_pct = s.get('score_percentage', 0)
            total = s.get('total_score', 0)
            max_s = s.get('max_possible_score', 0)
            band = s.get('scoring_band', '')
            pt = s.get('pass_threshold', 60)
            at = s.get('auto_approve_threshold', 80)
            contributing = s.get('contributing_rules', [])
        else:
            score_pct = s.score_percentage
            total = s.total_score
            max_s = s.max_possible_score
            band = s.scoring_band
            pt = s.pass_threshold
            at = s.auto_approve_threshold
            contributing = s.contributing_rules
        bar_filled = int(score_pct / 5)
        bar = "█" * bar_filled + "░" * (20 - bar_filled)
        print(f"\n  📊 Scoring:")
        print(f"     [{bar}] {score_pct:.1f}%")
        print(f"     Score : {total}/{max_s} pts | Band: {band.upper()}")
        print(f"     Thresholds → Pass: {pt} | Auto-Approve: {at}")
        if contributing:
            print(f"     Rules contributing:")
            for r in contributing:
                print(f"       ✓ {r['rule_name']} +{r['score']} pts")

    print(f"\n  Pipeline Stages:")
    for sr in result.stage_results:
        status = get_stage_attr(sr, 'status', '')
        status_val2 = status.value if hasattr(status, 'value') else str(status)
        icon = {"passed": "✓", "failed": "✗", "retrying": "↺"}.get(status_val2, "?")
        name = get_stage_attr(sr, 'stage_name', '')
        stype = get_stage_attr(sr, 'stage_type', '')
        dur = get_stage_attr(sr, 'duration_ms', 0)
        retries = get_stage_attr(sr, 'retry_count', 0)
        print(f"    {icon} {name} [{stype}] {dur:.0f}ms" +
              (f" (retried {retries}x)" if retries > 0 else ""))


print(DIVIDER)
print("  🏦  WORKFLOW DECISION PLATFORM — LIVE DEMO")
print(f"  Loan Approval Workflow v{config.version}")
print(DIVIDER)

# ─── DEMO 1: Happy Path — High Score ───────────────────────────────────────
print("\n\n📌 SCENARIO 1: STRONG APPLICANT (Approved)")
payload1 = {
    "applicant_id": GOOD_ID,
    "full_name": "Priya Sharma",
    "age": 35,
    "annual_income": 2400000.0,
    "credit_score": 820,
    "loan_amount": 3000000.0,
    "loan_purpose": "home_purchase",
    "employment_status": "employed",
    "application_date": "2024-01-15",
    "collateral_value": 2000000.0,
    "existing_debt": 150000.0,
    "guarantor_present": True
}
r1 = executor.execute(WorkflowRequest("loan_approval_v1", payload1), config)
print_result("Priya Sharma — 35yr, Income: ₹24L, Credit: 820, Collateral: ₹20L", r1)

# ─── DEMO 2: Rejection — Age ────────────────────────────────────────────────
print("\n\n📌 SCENARIO 2: AGE REJECTION")
payload2 = {**payload1, "applicant_id": "APP2024002", "full_name": "Riya Singh", "age": 19}
r2 = executor.execute(WorkflowRequest("loan_approval_v1", payload2), config)
print_result("Riya Singh — 19yr (under minimum age)", r2, show_scoring=False)

# ─── DEMO 3: Rejection — Low Credit ────────────────────────────────────────
print("\n\n📌 SCENARIO 3: CREDIT SCORE REJECTION")
payload3 = {**payload1, "applicant_id": "APP2024003", "full_name": "Ramesh Kumar",
            "credit_score": 520, "annual_income": 350000.0}
r3 = executor.execute(WorkflowRequest("loan_approval_v1", payload3), config)
print_result("Ramesh Kumar — Credit: 520 (below minimum threshold)", r3, show_scoring=False)

# ─── DEMO 4: Borderline — Low Score ─────────────────────────────────────────
print("\n\n📌 SCENARIO 4: BORDERLINE — SCORE REJECTION")
payload4 = {
    "applicant_id": "APP2024004",
    "full_name": "Sunita Rao",
    "age": 45,
    "annual_income": 280000.0,
    "credit_score": 620,
    "loan_amount": 1500000.0,
    "loan_purpose": "business",
    "employment_status": "self_employed",
    "application_date": "2024-01-15",
    "collateral_value": None,
    "existing_debt": None,
    "guarantor_present": False
}
r4 = executor.execute(WorkflowRequest("loan_approval_v1", payload4), config)
print_result("Sunita Rao — Self-employed, Low income, No collateral", r4)

# ─── DEMO 5: Idempotency / Duplicate ───────────────────────────────────────
print("\n\n📌 SCENARIO 5: DUPLICATE REQUEST (Idempotency)")
r5 = executor.execute(WorkflowRequest("loan_approval_v1", payload1), config)
print_result("Priya Sharma — SAME request submitted again", r5, show_scoring=False)

# ─── DEMO 6: Retry — Force Credit Bureau Failure ───────────────────────────
print("\n\n📌 SCENARIO 6: EXTERNAL DEPENDENCY FAILURE + RETRY")
ExternalDependencySimulator.force_succeed = {}
ExternalDependencySimulator.force_fail = {"credit_bureau_api": True}
payload6 = {**payload1, "applicant_id": "APP2024006", "full_name": "Vikram Nair"}
r6 = executor.execute(WorkflowRequest("loan_approval_v1", payload6), config)
ExternalDependencySimulator.force_fail = {}
ExternalDependencySimulator.force_succeed = {"credit_bureau_api": True, "fraud_detection_api": True}
print_result("Vikram Nair — Credit Bureau API down (forced failure → Manual Review)", r6, show_scoring=False)

# ─── AUDIT TRAIL ────────────────────────────────────────────────────────────
print(DIVIDER)
print("  📋 AUDIT TRAIL — Scenario 1 (Priya Sharma)")
print(DIVIDER)
trail = al.get_audit_trail(r1.request_id)
for entry in trail[:14]:
    print(f"  [{entry['timestamp'][11:19]}] {entry['event_type']:<32}" +
          (f" stage={entry['stage_id']}" if entry.get('stage_id') else "") +
          (f" rule={entry['rule_id']}" if entry.get('rule_id') else ""))
if len(trail) > 14:
    print(f"  ... and {len(trail)-14} more events")

print(DIVIDER)
print(f"\n  ✅ Demo complete!")
print(f"\n  Request IDs for API inspection:")
print(f"     ✅ Approved   : {r1.request_id}")
print(f"     ❌ Age fail   : {r2.request_id}")
print(f"     ♻️  Duplicate  : {r5.request_id}")
print(f"     🔍 Retry/MR   : {r6.request_id}")
print(f"\n  To run the server: python3 api/server.py")
print(f"  Then:  curl http://localhost:8080/explain/{r1.request_id}")
print(DIVIDER)

if os.path.exists("demo.db"):
    os.remove("demo.db")
