"""
test_platform.py - Comprehensive test suite for the Workflow Decision Platform.

Test classes:
  TestSchemaValidation      — missing fields, wrong types, optional fields
  TestMandatoryRules        — age/income/employment rejections; pipeline short-circuit
  TestIdempotency           — duplicate detection, no reprocessing, different payloads
  TestRetryLogic            — failure triggers retry, exponential backoff, audit records
  TestScoring               — score bands, auto-approve, pass, reject, contributing rules
  TestScoringBands          — band relative to thresholds (not raw %)
  TestAuditTrail            — trail creation, event types, rule evaluations, ordering
  TestStateManagement       — persistence, history, list/filter, pagination
  TestConfigLoader          — load, hot-reload, validation errors
  TestConfigValidation      — invalid stage types, missing fields, bad on_failure
  TestRulesEngine           — comparisons, arithmetic, membership, None, DotDict, booleans
  TestMultiExternalContext  — two external stages don't overwrite each other's context
  TestVendorWorkflow        — vendor approval workflow end-to-end
  TestRestAPI               — HTTP endpoints: submit, get, audit, explain, health
  TestEdgeCases             — unknown workflow, boolean fields, score boundary exact values
"""

import sys
import os
import json
import shutil
import tempfile
import threading
import unittest
import http.client

sys.path.insert(0, os.path.dirname(os.path.dirname(__file__)))

from core.config_loader import ConfigLoader, ConfigValidationError
from core.state_manager import StateManager, AuditLogger, init_db
from core.workflow_executor import WorkflowExecutor
from core.external_deps import ExternalDependencySimulator
from models.models import WorkflowRequest, WorkflowStatus, DecisionType, RuleOutcome

CONFIG_DIR = os.path.join(os.path.dirname(os.path.dirname(__file__)), "config")


# ─── Shared fixtures ────────────────────────────────────────────────────────

GOOD_LOAN = {
    "applicant_id": "PRIYA2024",    # deterministic: fraud=1, no default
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

BORDERLINE_LOAN = {
    **GOOD_LOAN,
    "applicant_id": "GOODAPPLICANT",  # fraud=18, no default — just above threshold
    "credit_score": 640,
    "annual_income": 500000.0,
    "loan_amount": 1500000.0,
    "collateral_value": None,
    "guarantor_present": False,
    "existing_debt": None,
}


def make_executor(db_path):
    init_db(db_path)
    return WorkflowExecutor(StateManager(), AuditLogger()), StateManager(), AuditLogger()


def force_succeed():
    ExternalDependencySimulator.force_succeed = {
        "credit_bureau_api": True, "fraud_detection_api": True,
        "compliance_api": True
    }


def force_fail_all():
    ExternalDependencySimulator.force_fail = {
        "credit_bureau_api": True, "fraud_detection_api": True,
        "compliance_api": True
    }


def clear_force():
    ExternalDependencySimulator.force_fail = {}
    ExternalDependencySimulator.force_succeed = {}


# ─── TestSchemaValidation ────────────────────────────────────────────────────

class TestSchemaValidation(unittest.TestCase):

    def setUp(self):
        self.tmpdir = tempfile.mkdtemp()
        self.executor, self.sm, self.al = make_executor(os.path.join(self.tmpdir, "t.db"))
        self.config = ConfigLoader(CONFIG_DIR).get("loan_approval_v1")

    def tearDown(self):
        shutil.rmtree(self.tmpdir, ignore_errors=True)

    def test_missing_required_field_rejected(self):
        payload = {k: v for k, v in GOOD_LOAN.items() if k != "credit_score"}
        r = self.executor.execute(WorkflowRequest("loan_approval_v1", payload), self.config)
        self.assertEqual(r.status, WorkflowStatus.REJECTED)
        self.assertIn("credit_score", r.decision_reason)

    def test_missing_multiple_fields_lists_all(self):
        payload = {k: v for k, v in GOOD_LOAN.items() if k not in ("age", "credit_score")}
        r = self.executor.execute(WorkflowRequest("loan_approval_v1", payload), self.config)
        self.assertEqual(r.status, WorkflowStatus.REJECTED)
        self.assertIn("age", r.decision_reason)
        self.assertIn("credit_score", r.decision_reason)

    def test_wrong_type_integer_field(self):
        r = self.executor.execute(
            WorkflowRequest("loan_approval_v1", {**GOOD_LOAN, "age": "thirty-five"}),
            self.config
        )
        self.assertEqual(r.status, WorkflowStatus.REJECTED)
        self.assertIn("age", r.decision_reason)

    def test_wrong_type_float_field(self):
        r = self.executor.execute(
            WorkflowRequest("loan_approval_v1", {**GOOD_LOAN, "annual_income": "high"}),
            self.config
        )
        self.assertEqual(r.status, WorkflowStatus.REJECTED)

    def test_optional_field_absent_is_allowed(self):
        payload = {k: v for k, v in GOOD_LOAN.items()
                   if k not in ("collateral_value", "existing_debt", "guarantor_present")}
        # Should not be rejected purely for missing optional fields
        r = self.executor.execute(WorkflowRequest("loan_approval_v1", payload), self.config)
        # Rejection may still happen on rules, but not on schema validation
        self.assertNotIn("Schema validation failed", r.decision_reason)

    def test_schema_error_produces_no_stage_results(self):
        payload = {k: v for k, v in GOOD_LOAN.items() if k != "full_name"}
        r = self.executor.execute(WorkflowRequest("loan_approval_v1", payload), self.config)
        self.assertEqual(len(r.stage_results), 0)

    def test_valid_payload_passes_schema(self):
        force_succeed()
        r = self.executor.execute(WorkflowRequest("loan_approval_v1", GOOD_LOAN), self.config)
        clear_force()
        self.assertNotIn("Schema validation failed", r.decision_reason)
        self.assertGreater(len(r.stage_results), 0)

    def test_boolean_field_accepted(self):
        payload = {**GOOD_LOAN, "guarantor_present": False}
        force_succeed()
        r = self.executor.execute(WorkflowRequest("loan_approval_v1", payload), self.config)
        clear_force()
        self.assertNotIn("Schema validation failed", r.decision_reason)


# ─── TestMandatoryRules ──────────────────────────────────────────────────────

class TestMandatoryRules(unittest.TestCase):

    def setUp(self):
        self.tmpdir = tempfile.mkdtemp()
        self.executor, self.sm, self.al = make_executor(os.path.join(self.tmpdir, "t.db"))
        self.config = ConfigLoader(CONFIG_DIR).get("loan_approval_v1")

    def tearDown(self):
        clear_force()
        shutil.rmtree(self.tmpdir, ignore_errors=True)

    def test_underage_rejected(self):
        r = self.executor.execute(
            WorkflowRequest("loan_approval_v1", {**GOOD_LOAN, "applicant_id": "U01", "age": 19}),
            self.config
        )
        self.assertEqual(r.status, WorkflowStatus.REJECTED)
        self.assertIn("21", r.decision_reason)

    def test_overage_rejected(self):
        r = self.executor.execute(
            WorkflowRequest("loan_approval_v1", {**GOOD_LOAN, "applicant_id": "U02", "age": 70}),
            self.config
        )
        self.assertEqual(r.status, WorkflowStatus.REJECTED)
        self.assertIn("65", r.decision_reason)

    def test_income_below_minimum_rejected(self):
        r = self.executor.execute(
            WorkflowRequest("loan_approval_v1", {**GOOD_LOAN, "applicant_id": "U03",
                                                  "annual_income": 150000.0}),
            self.config
        )
        self.assertEqual(r.status, WorkflowStatus.REJECTED)

    def test_unemployed_rejected(self):
        r = self.executor.execute(
            WorkflowRequest("loan_approval_v1", {**GOOD_LOAN, "applicant_id": "U04",
                                                  "employment_status": "unemployed"}),
            self.config
        )
        self.assertEqual(r.status, WorkflowStatus.REJECTED)

    def test_mandatory_failure_stops_pipeline_at_stage_1(self):
        r = self.executor.execute(
            WorkflowRequest("loan_approval_v1", {**GOOD_LOAN, "applicant_id": "U05", "age": 17}),
            self.config
        )
        # Pipeline must halt — only the eligibility stage should have run
        self.assertEqual(len(r.stage_results), 1)
        self.assertEqual(r.stage_results[0].stage_id, "eligibility_check")

    def test_rejection_decision_is_auto_rejected(self):
        r = self.executor.execute(
            WorkflowRequest("loan_approval_v1", {**GOOD_LOAN, "applicant_id": "U06", "age": 17}),
            self.config
        )
        self.assertEqual(r.decision, DecisionType.AUTO_REJECTED)

    def test_failed_stage_status(self):
        r = self.executor.execute(
            WorkflowRequest("loan_approval_v1", {**GOOD_LOAN, "applicant_id": "U07", "age": 17}),
            self.config
        )
        from models.models import StageStatus
        self.assertEqual(r.stage_results[0].status, StageStatus.FAILED)


# ─── TestIdempotency ─────────────────────────────────────────────────────────

class TestIdempotency(unittest.TestCase):

    def setUp(self):
        self.tmpdir = tempfile.mkdtemp()
        self.executor, self.sm, self.al = make_executor(os.path.join(self.tmpdir, "t.db"))
        self.config = ConfigLoader(CONFIG_DIR).get("loan_approval_v1")
        force_succeed()

    def tearDown(self):
        clear_force()
        shutil.rmtree(self.tmpdir, ignore_errors=True)

    def test_same_payload_detected_as_duplicate(self):
        r1 = self.executor.execute(WorkflowRequest("loan_approval_v1", GOOD_LOAN), self.config)
        r2 = self.executor.execute(WorkflowRequest("loan_approval_v1", GOOD_LOAN), self.config)
        self.assertFalse(r1.is_duplicate)
        self.assertTrue(r2.is_duplicate)

    def test_duplicate_returns_same_status(self):
        r1 = self.executor.execute(WorkflowRequest("loan_approval_v1", GOOD_LOAN), self.config)
        r2 = self.executor.execute(WorkflowRequest("loan_approval_v1", GOOD_LOAN), self.config)
        self.assertEqual(r1.status, r2.status)
        self.assertEqual(r1.decision_reason, r2.decision_reason)

    def test_duplicate_references_original_request_id(self):
        r1 = self.executor.execute(WorkflowRequest("loan_approval_v1", GOOD_LOAN), self.config)
        r2 = self.executor.execute(WorkflowRequest("loan_approval_v1", GOOD_LOAN), self.config)
        self.assertEqual(r2.original_request_id, r1.request_id)

    def test_different_loan_amount_is_not_duplicate(self):
        r1 = self.executor.execute(WorkflowRequest("loan_approval_v1", GOOD_LOAN), self.config)
        r2 = self.executor.execute(
            WorkflowRequest("loan_approval_v1", {**GOOD_LOAN, "loan_amount": 1000000.0}),
            self.config
        )
        self.assertFalse(r1.is_duplicate)
        self.assertFalse(r2.is_duplicate)

    def test_different_applicant_is_not_duplicate(self):
        r1 = self.executor.execute(WorkflowRequest("loan_approval_v1", GOOD_LOAN), self.config)
        r2 = self.executor.execute(
            WorkflowRequest("loan_approval_v1", {**GOOD_LOAN, "applicant_id": "SOMEONE_ELSE"}),
            self.config
        )
        self.assertFalse(r2.is_duplicate)

    def test_duplicate_audit_event_recorded(self):
        r1 = self.executor.execute(WorkflowRequest("loan_approval_v1", GOOD_LOAN), self.config)
        r2 = self.executor.execute(WorkflowRequest("loan_approval_v1", GOOD_LOAN), self.config)
        # duplicate_detected is logged on the ORIGINAL request id so it's auditable
        trail = self.al.get_audit_trail(r1.request_id)
        event_types = [e["event_type"] for e in trail]
        self.assertIn("duplicate_detected", event_types)
        # The duplicate event records the new request id that was a duplicate
        dup_event = next(e for e in trail if e["event_type"] == "duplicate_detected")
        self.assertIn("duplicate_request_id", dup_event["details"])

    def test_triple_submission_all_duplicates_after_first(self):
        r1 = self.executor.execute(WorkflowRequest("loan_approval_v1", GOOD_LOAN), self.config)
        r2 = self.executor.execute(WorkflowRequest("loan_approval_v1", GOOD_LOAN), self.config)
        r3 = self.executor.execute(WorkflowRequest("loan_approval_v1", GOOD_LOAN), self.config)
        self.assertFalse(r1.is_duplicate)
        self.assertTrue(r2.is_duplicate)
        self.assertTrue(r3.is_duplicate)
        self.assertEqual(r2.original_request_id, r1.request_id)
        self.assertEqual(r3.original_request_id, r1.request_id)


# ─── TestRetryLogic ──────────────────────────────────────────────────────────

class TestRetryLogic(unittest.TestCase):

    def setUp(self):
        self.tmpdir = tempfile.mkdtemp()
        self.executor, self.sm, self.al = make_executor(os.path.join(self.tmpdir, "t.db"))
        self.config = ConfigLoader(CONFIG_DIR).get("loan_approval_v1")

    def tearDown(self):
        clear_force()
        shutil.rmtree(self.tmpdir, ignore_errors=True)

    def _unique(self, suffix=""):
        return {**GOOD_LOAN, "applicant_id": f"RETRY_{suffix}"}

    def test_credit_bureau_failure_triggers_manual_review(self):
        ExternalDependencySimulator.force_fail = {"credit_bureau_api": True}
        r = self.executor.execute(
            WorkflowRequest("loan_approval_v1", self._unique("MR1")), self.config
        )
        self.assertEqual(r.status, WorkflowStatus.MANUAL_REVIEW)

    def test_retry_count_recorded_in_stage_result(self):
        ExternalDependencySimulator.force_fail = {"credit_bureau_api": True}
        r = self.executor.execute(
            WorkflowRequest("loan_approval_v1", self._unique("RC1")), self.config
        )
        credit_stage = next(
            (s for s in r.stage_results if s.stage_id == "credit_bureau_check"), None
        )
        self.assertIsNotNone(credit_stage)
        self.assertGreater(credit_stage.retry_count, 0)

    def test_audit_records_retry_attempts_with_correct_count(self):
        ExternalDependencySimulator.force_fail = {"credit_bureau_api": True}
        req = WorkflowRequest("loan_approval_v1", self._unique("ARC1"))
        self.executor.execute(req, self.config)
        trail = self.al.get_audit_trail(req.request_id)
        retries = [e for e in trail if e["event_type"] == "retry_attempted"]
        # Config has max_retries=3, so we expect 4 attempts (1 original + 3 retries)
        max_retries = self.config.get_stage("credit_bureau_check").get("max_retries", 3)
        self.assertEqual(len(retries), max_retries + 1)

    def test_audit_retry_details_include_dependency_name(self):
        ExternalDependencySimulator.force_fail = {"credit_bureau_api": True}
        req = WorkflowRequest("loan_approval_v1", self._unique("ARD1"))
        self.executor.execute(req, self.config)
        trail = self.al.get_audit_trail(req.request_id)
        retry = next(e for e in trail if e["event_type"] == "retry_attempted")
        self.assertEqual(retry["details"]["dependency"], "credit_bureau_api")

    def test_successful_after_eligible_failure_proceeds(self):
        # Without forcing failure, the credit bureau succeeds occasionally
        ExternalDependencySimulator.force_succeed = {"credit_bureau_api": True,
                                                      "fraud_detection_api": True}
        r = self.executor.execute(
            WorkflowRequest("loan_approval_v1", self._unique("SUC1")), self.config
        )
        # Should reach beyond credit bureau stage
        stage_ids = [s.stage_id for s in r.stage_results]
        self.assertIn("credit_bureau_check", stage_ids)

    def test_error_message_stored_in_failed_stage(self):
        ExternalDependencySimulator.force_fail = {"credit_bureau_api": True}
        r = self.executor.execute(
            WorkflowRequest("loan_approval_v1", self._unique("EM1")), self.config
        )
        credit_stage = next(s for s in r.stage_results if s.stage_id == "credit_bureau_check")
        self.assertNotEqual(credit_stage.error_message, "")


# ─── TestScoring ─────────────────────────────────────────────────────────────

class TestScoring(unittest.TestCase):

    def setUp(self):
        self.tmpdir = tempfile.mkdtemp()
        self.executor, self.sm, self.al = make_executor(os.path.join(self.tmpdir, "t.db"))
        self.config = ConfigLoader(CONFIG_DIR).get("loan_approval_v1")
        force_succeed()

    def tearDown(self):
        clear_force()
        shutil.rmtree(self.tmpdir, ignore_errors=True)

    def test_strong_applicant_approved(self):
        r = self.executor.execute(WorkflowRequest("loan_approval_v1", GOOD_LOAN), self.config)
        self.assertEqual(r.status, WorkflowStatus.APPROVED)
        self.assertIsNotNone(r.scoring)

    def test_auto_approve_decision_type(self):
        r = self.executor.execute(WorkflowRequest("loan_approval_v1", GOOD_LOAN), self.config)
        self.assertEqual(r.decision, DecisionType.AUTO_APPROVED)

    def test_scoring_summary_fields_present(self):
        r = self.executor.execute(WorkflowRequest("loan_approval_v1", GOOD_LOAN), self.config)
        s = r.scoring
        self.assertIsNotNone(s)
        self.assertGreater(s.total_score, 0)
        self.assertGreater(s.max_possible_score, 0)
        self.assertGreater(s.score_percentage, 0)
        self.assertIn(s.scoring_band, ["excellent", "good", "fair", "poor"])

    def test_contributing_rules_listed_and_non_empty(self):
        r = self.executor.execute(WorkflowRequest("loan_approval_v1", GOOD_LOAN), self.config)
        self.assertIsNotNone(r.scoring)
        self.assertGreater(len(r.scoring.contributing_rules), 0)
        for rule in r.scoring.contributing_rules:
            self.assertIn("rule_id", rule)
            self.assertIn("rule_name", rule)
            self.assertIn("score", rule)
            self.assertGreater(rule["score"], 0)

    def test_score_approved_path(self):
        # GOODAPPLICANT: fraud=18, no default — borderline applicant
        r = self.executor.execute(
            WorkflowRequest("loan_approval_v1", BORDERLINE_LOAN), self.config
        )
        # May be approved or rejected depending on score, but decision_type must be consistent
        if r.status == WorkflowStatus.APPROVED:
            self.assertIn(r.decision, [DecisionType.AUTO_APPROVED, DecisionType.SCORE_APPROVED])
        else:
            self.assertIn(r.decision, [DecisionType.SCORE_REJECTED, DecisionType.AUTO_REJECTED])

    def test_score_threshold_in_decision_reason(self):
        r = self.executor.execute(WorkflowRequest("loan_approval_v1", GOOD_LOAN), self.config)
        self.assertIn(str(int(self.config.get_auto_approve_threshold())), r.decision_reason)

    def test_score_not_accumulated_from_failed_rules(self):
        # A rule that definitely fails should not add to the score
        r = self.executor.execute(WorkflowRequest("loan_approval_v1", GOOD_LOAN), self.config)
        if r.scoring:
            # Total score must equal sum of contributing_rules
            expected = sum(cr["score"] for cr in r.scoring.contributing_rules)
            self.assertAlmostEqual(r.scoring.total_score, expected, places=2)


# ─── TestScoringBands ────────────────────────────────────────────────────────

class TestScoringBands(unittest.TestCase):
    """
    Scoring bands must be relative to thresholds — not raw score/max %.
    A score >= auto_approve_threshold must always show 'excellent'.
    A score >= pass_threshold must always show 'good' or better.
    """

    def setUp(self):
        self.tmpdir = tempfile.mkdtemp()
        self.executor, self.sm, self.al = make_executor(os.path.join(self.tmpdir, "t.db"))
        self.config = ConfigLoader(CONFIG_DIR).get("loan_approval_v1")
        force_succeed()

    def tearDown(self):
        clear_force()
        shutil.rmtree(self.tmpdir, ignore_errors=True)

    def test_auto_approved_score_shows_excellent_band(self):
        r = self.executor.execute(WorkflowRequest("loan_approval_v1", GOOD_LOAN), self.config)
        if r.decision == DecisionType.AUTO_APPROVED:
            self.assertEqual(r.scoring.scoring_band, "excellent",
                             f"Expected 'excellent' for auto-approved, got "
                             f"'{r.scoring.scoring_band}' (score={r.scoring.total_score})")

    def test_score_approved_shows_good_band(self):
        # Borderline applicant: if score-approved, band must be 'good'
        r = self.executor.execute(
            WorkflowRequest("loan_approval_v1", BORDERLINE_LOAN), self.config
        )
        if r.decision == DecisionType.SCORE_APPROVED:
            self.assertIn(r.scoring.scoring_band, ["good", "excellent"],
                          f"Score-approved must be 'good' or 'excellent', "
                          f"got '{r.scoring.scoring_band}'")

    def test_rejected_score_shows_poor_or_fair(self):
        # Low-score applicant: band must reflect below-pass status
        payload = {
            **GOOD_LOAN,
            "applicant_id": "LOWSCORE01",
            "credit_score": 610,
            "annual_income": 210000.0,
            "loan_amount": 1800000.0,
            "collateral_value": None,
            "guarantor_present": False,
            "existing_debt": None,
        }
        r = self.executor.execute(WorkflowRequest("loan_approval_v1", payload), self.config)
        if r.scoring and r.status == WorkflowStatus.REJECTED:
            self.assertIn(r.scoring.scoring_band, ["poor", "fair"],
                          f"Rejected applicant should be poor/fair band, "
                          f"got '{r.scoring.scoring_band}'")

    def test_band_thresholds_match_config(self):
        # Construct executor and call _build_scoring directly
        from core.workflow_executor import WorkflowExecutor
        ex = WorkflowExecutor(StateManager(), AuditLogger())

        auto = self.config.get_auto_approve_threshold()
        pass_ = self.config.get_pass_threshold()

        s_excellent = ex._build_scoring(auto, 170, self.config, [])
        s_good      = ex._build_scoring(pass_, 170, self.config, [])
        s_fair      = ex._build_scoring(pass_ * 0.7, 170, self.config, [])
        s_poor      = ex._build_scoring(pass_ * 0.3, 170, self.config, [])

        self.assertEqual(s_excellent.scoring_band, "excellent")
        self.assertEqual(s_good.scoring_band, "good")
        self.assertEqual(s_fair.scoring_band, "fair")
        self.assertEqual(s_poor.scoring_band, "poor")


# ─── TestAuditTrail ──────────────────────────────────────────────────────────

class TestAuditTrail(unittest.TestCase):

    def setUp(self):
        self.tmpdir = tempfile.mkdtemp()
        self.executor, self.sm, self.al = make_executor(os.path.join(self.tmpdir, "t.db"))
        self.config = ConfigLoader(CONFIG_DIR).get("loan_approval_v1")
        force_succeed()

    def tearDown(self):
        clear_force()
        shutil.rmtree(self.tmpdir, ignore_errors=True)

    def test_audit_trail_is_non_empty(self):
        req = WorkflowRequest("loan_approval_v1", GOOD_LOAN)
        self.executor.execute(req, self.config)
        trail = self.al.get_audit_trail(req.request_id)
        self.assertGreater(len(trail), 0)

    def test_workflow_started_event_present(self):
        req = WorkflowRequest("loan_approval_v1", GOOD_LOAN)
        self.executor.execute(req, self.config)
        trail = self.al.get_audit_trail(req.request_id)
        types = [e["event_type"] for e in trail]
        self.assertIn("workflow_started", types)

    def test_workflow_completed_event_present(self):
        req = WorkflowRequest("loan_approval_v1", GOOD_LOAN)
        self.executor.execute(req, self.config)
        trail = self.al.get_audit_trail(req.request_id)
        types = [e["event_type"] for e in trail]
        self.assertIn("workflow_completed", types)

    def test_stage_started_and_completed_for_each_stage(self):
        req = WorkflowRequest("loan_approval_v1", GOOD_LOAN)
        result = self.executor.execute(req, self.config)
        trail = self.al.get_audit_trail(req.request_id)
        started_stages  = {e["stage_id"] for e in trail if e["event_type"] == "stage_started"}
        completed_stages = {e["stage_id"] for e in trail if e["event_type"] == "stage_completed"}
        run_stages = {s.stage_id for s in result.stage_results}
        self.assertEqual(started_stages, run_stages)
        self.assertEqual(completed_stages, run_stages)

    def test_rule_evaluated_events_present(self):
        req = WorkflowRequest("loan_approval_v1", GOOD_LOAN)
        self.executor.execute(req, self.config)
        trail = self.al.get_audit_trail(req.request_id)
        rule_events = [e for e in trail if e["event_type"] == "rule_evaluated"]
        self.assertGreater(len(rule_events), 0)

    def test_rule_event_has_rule_id_and_stage_id(self):
        req = WorkflowRequest("loan_approval_v1", GOOD_LOAN)
        self.executor.execute(req, self.config)
        trail = self.al.get_audit_trail(req.request_id)
        rule_events = [e for e in trail if e["event_type"] == "rule_evaluated"]
        for evt in rule_events:
            self.assertNotEqual(evt["rule_id"], "")
            self.assertNotEqual(evt["stage_id"], "")

    def test_audit_events_in_chronological_order(self):
        req = WorkflowRequest("loan_approval_v1", GOOD_LOAN)
        self.executor.execute(req, self.config)
        trail = self.al.get_audit_trail(req.request_id)
        timestamps = [e["timestamp"] for e in trail]
        self.assertEqual(timestamps, sorted(timestamps))

    def test_rejection_audit_shows_reason_in_completed_event(self):
        req = WorkflowRequest("loan_approval_v1", {**GOOD_LOAN, "applicant_id": "UREJ", "age": 17})
        self.executor.execute(req, self.config)
        trail = self.al.get_audit_trail(req.request_id)
        completed = next(e for e in trail if e["event_type"] == "workflow_completed")
        self.assertIn("reason", completed["details"])
        self.assertNotEqual(completed["details"]["reason"], "")

    def test_workflow_completed_records_duration(self):
        req = WorkflowRequest("loan_approval_v1", GOOD_LOAN)
        self.executor.execute(req, self.config)
        trail = self.al.get_audit_trail(req.request_id)
        completed = next(e for e in trail if e["event_type"] == "workflow_completed")
        self.assertIn("duration_ms", completed["details"])
        self.assertGreater(completed["details"]["duration_ms"], 0)


# ─── TestStateManagement ─────────────────────────────────────────────────────

class TestStateManagement(unittest.TestCase):

    def setUp(self):
        self.tmpdir = tempfile.mkdtemp()
        self.executor, self.sm, self.al = make_executor(os.path.join(self.tmpdir, "t.db"))
        self.config = ConfigLoader(CONFIG_DIR).get("loan_approval_v1")

    def tearDown(self):
        clear_force()
        shutil.rmtree(self.tmpdir, ignore_errors=True)

    def test_request_persisted_after_execution(self):
        req = WorkflowRequest("loan_approval_v1",
                               {**GOOD_LOAN, "applicant_id": "PERS01", "age": 17})
        self.executor.execute(req, self.config)
        stored = self.sm.get_request(req.request_id)
        self.assertIsNotNone(stored)
        self.assertEqual(stored["request_id"], req.request_id)
        self.assertEqual(stored["workflow_id"], "loan_approval_v1")

    def test_result_stored_and_parseable(self):
        req = WorkflowRequest("loan_approval_v1",
                               {**GOOD_LOAN, "applicant_id": "PERS02", "age": 17})
        self.executor.execute(req, self.config)
        stored = self.sm.get_request(req.request_id)
        self.assertIsNotNone(stored.get("result"))
        self.assertIsInstance(stored["result"], dict)
        self.assertIn("status", stored["result"])

    def test_status_history_contains_in_progress(self):
        req = WorkflowRequest("loan_approval_v1",
                               {**GOOD_LOAN, "applicant_id": "HIST01", "age": 17})
        self.executor.execute(req, self.config)
        history = self.sm.get_history(req.request_id)
        statuses = [h["new_status"] for h in history]
        self.assertIn("in_progress", statuses)

    def test_final_status_in_history(self):
        req = WorkflowRequest("loan_approval_v1",
                               {**GOOD_LOAN, "applicant_id": "HIST02", "age": 17})
        r = self.executor.execute(req, self.config)
        history = self.sm.get_history(req.request_id)
        final_statuses = [h["new_status"] for h in history]
        self.assertIn(r.status.value, final_statuses)

    def test_list_requests_returns_submitted(self):
        for i in range(3):
            payload = {**GOOD_LOAN, "applicant_id": f"LIST{i:03d}", "age": 17}
            self.executor.execute(WorkflowRequest("loan_approval_v1", payload), self.config)
        requests = self.sm.list_requests(workflow_id="loan_approval_v1")
        self.assertGreaterEqual(len(requests), 3)

    def test_list_requests_filter_by_status(self):
        for i in range(3):
            payload = {**GOOD_LOAN, "applicant_id": f"FILT{i:03d}", "age": 17}
            self.executor.execute(WorkflowRequest("loan_approval_v1", payload), self.config)
        rejected = self.sm.list_requests(workflow_id="loan_approval_v1", status="rejected")
        for r in rejected:
            self.assertEqual(r["status"], "rejected")

    def test_pagination_offset(self):
        for i in range(5):
            payload = {**GOOD_LOAN, "applicant_id": f"PAG{i:03d}", "age": 17}
            self.executor.execute(WorkflowRequest("loan_approval_v1", payload), self.config)
        page1 = self.sm.list_requests(workflow_id="loan_approval_v1", limit=3, offset=0)
        page2 = self.sm.list_requests(workflow_id="loan_approval_v1", limit=3, offset=3)
        ids1 = {r["request_id"] for r in page1}
        ids2 = {r["request_id"] for r in page2}
        self.assertEqual(len(ids1.intersection(ids2)), 0)

    def test_nonexistent_request_returns_none(self):
        result = self.sm.get_request("nonexistent-uuid-12345")
        self.assertIsNone(result)


# ─── TestConfigLoader ────────────────────────────────────────────────────────

class TestConfigLoader(unittest.TestCase):

    def test_loan_config_loads(self):
        loader = ConfigLoader(CONFIG_DIR)
        config = loader.get("loan_approval_v1")
        self.assertIsNotNone(config)
        self.assertEqual(config.workflow_id, "loan_approval_v1")

    def test_vendor_config_loads(self):
        loader = ConfigLoader(CONFIG_DIR)
        config = loader.get("vendor_approval_v1")
        self.assertIsNotNone(config)
        self.assertEqual(config.workflow_id, "vendor_approval_v1")

    def test_multiple_workflows_discovered(self):
        loader = ConfigLoader(CONFIG_DIR)
        self.assertGreaterEqual(len(loader.list_workflows()), 2)

    def test_stage_order_sorted(self):
        loader = ConfigLoader(CONFIG_DIR)
        config = loader.get("loan_approval_v1")
        orders = [s["order"] for s in config.stages]
        self.assertEqual(orders, sorted(orders))

    def test_unknown_workflow_returns_none(self):
        loader = ConfigLoader(CONFIG_DIR)
        self.assertIsNone(loader.get("nonexistent_workflow"))

    def test_hot_reload_detects_file_change(self):
        tmpdir = tempfile.mkdtemp()
        try:
            cfg_path = os.path.join(tmpdir, "hot_test.json")
            base_config = {
                "workflow_id": "hot_test", "name": "Hot Test", "version": "1",
                "idempotency_key_fields": ["id"],
                "input_schema": {"required": ["id"], "optional": [], "types": {"id": "string"}},
                "stages": [{"stage_id": "s1", "name": "Stage 1", "type": "rules_evaluation",
                             "order": 1, "on_failure": "reject",
                             "rules": [{"rule_id": "r1", "name": "R1",
                                        "condition": "True", "mandatory": False,
                                        "score_impact": 0}]}]
            }
            with open(cfg_path, "w") as f:
                json.dump(base_config, f)

            loader = ConfigLoader(tmpdir)
            self.assertEqual(loader.get("hot_test").name, "Hot Test")

            # Simulate file change
            import time as _time
            _time.sleep(0.05)
            base_config["name"] = "Hot Test V2"
            with open(cfg_path, "w") as f:
                json.dump(base_config, f)
            # Touch the mtime so hot-reload triggers
            os.utime(cfg_path, None)

            reloaded = loader.get("hot_test")
            self.assertEqual(reloaded.name, "Hot Test V2")
        finally:
            shutil.rmtree(tmpdir, ignore_errors=True)


# ─── TestConfigValidation ────────────────────────────────────────────────────

class TestConfigValidation(unittest.TestCase):

    def _make_config(self, overrides: dict) -> dict:
        base = {
            "workflow_id": "test_wf", "name": "Test WF", "version": "1",
            "idempotency_key_fields": ["id"],
            "input_schema": {"required": ["id"], "optional": [], "types": {"id": "string"}},
            "stages": [
                {"stage_id": "s1", "name": "S1", "type": "rules_evaluation",
                 "order": 1, "on_failure": "reject",
                 "rules": [{"rule_id": "r1", "name": "R1",
                             "condition": "True", "mandatory": False, "score_impact": 0}]}
            ]
        }
        base.update(overrides)
        return base

    def test_invalid_stage_type_raises(self):
        from models.models import WorkflowStatus
        from core.config_loader import WorkflowConfig, ConfigValidationError
        bad = self._make_config({})
        bad["stages"][0]["type"] = "magic_stage"
        with self.assertRaises(ConfigValidationError):
            WorkflowConfig(bad)

    def test_invalid_on_failure_raises(self):
        from core.config_loader import WorkflowConfig, ConfigValidationError
        bad = self._make_config({})
        bad["stages"][0]["on_failure"] = "explode"
        with self.assertRaises(ConfigValidationError):
            WorkflowConfig(bad)

    def test_external_dep_missing_dependency_key_raises(self):
        from core.config_loader import WorkflowConfig, ConfigValidationError
        bad = self._make_config({})
        bad["stages"][0]["type"] = "external_dependency"
        # no "dependency" key set
        with self.assertRaises(ConfigValidationError):
            WorkflowConfig(bad)

    def test_duplicate_stage_id_raises(self):
        from core.config_loader import WorkflowConfig, ConfigValidationError
        bad = self._make_config({})
        bad["stages"].append(dict(bad["stages"][0]))
        with self.assertRaises(ConfigValidationError):
            WorkflowConfig(bad)

    def test_rule_missing_condition_raises(self):
        from core.config_loader import WorkflowConfig, ConfigValidationError
        bad = self._make_config({})
        del bad["stages"][0]["rules"][0]["condition"]
        with self.assertRaises(ConfigValidationError):
            WorkflowConfig(bad)

    def test_empty_stages_raises(self):
        from core.config_loader import WorkflowConfig, ConfigValidationError
        bad = self._make_config({"stages": []})
        with self.assertRaises(ConfigValidationError):
            WorkflowConfig(bad)

    def test_valid_config_does_not_raise(self):
        from core.config_loader import WorkflowConfig
        good = self._make_config({})
        config = WorkflowConfig(good)
        self.assertEqual(config.workflow_id, "test_wf")


# ─── TestRulesEngine ─────────────────────────────────────────────────────────

class TestRulesEngine(unittest.TestCase):

    def setUp(self):
        from core.rules_engine import RulesEngine
        self.engine = RulesEngine()

    def _rule(self, condition, mandatory=False, score=0, reason=""):
        return {"rule_id": "r1", "name": "Test Rule", "condition": condition,
                "mandatory": mandatory, "score_impact": score, "rejection_reason": reason}

    def test_simple_gte_passes(self):
        r = self.engine.evaluate_rule(self._rule("age >= 21"), {"age": 25})
        self.assertEqual(r.outcome, RuleOutcome.PASSED)

    def test_simple_gte_fails(self):
        r = self.engine.evaluate_rule(self._rule("age >= 21", reason="Too young"), {"age": 18})
        self.assertEqual(r.outcome, RuleOutcome.FAILED)
        self.assertEqual(r.reason, "Too young")

    def test_arithmetic_expression(self):
        r = self.engine.evaluate_rule(
            self._rule("(loan_amount / annual_income) <= 2.0"),
            {"loan_amount": 1000000, "annual_income": 800000}
        )
        self.assertEqual(r.outcome, RuleOutcome.PASSED)

    def test_membership_in_list(self):
        r = self.engine.evaluate_rule(
            self._rule("status in ['employed', 'self_employed']"),
            {"status": "employed"}
        )
        self.assertEqual(r.outcome, RuleOutcome.PASSED)

    def test_membership_not_in_list(self):
        r = self.engine.evaluate_rule(
            self._rule("status in ['employed', 'self_employed']"),
            {"status": "unemployed"}
        )
        self.assertEqual(r.outcome, RuleOutcome.FAILED)

    def test_none_field_is_none(self):
        r = self.engine.evaluate_rule(
            self._rule("collateral is None"), {"collateral": None}
        )
        self.assertEqual(r.outcome, RuleOutcome.PASSED)

    def test_none_field_is_not_none(self):
        r = self.engine.evaluate_rule(
            self._rule("collateral is not None"), {"collateral": None}
        )
        self.assertEqual(r.outcome, RuleOutcome.FAILED)

    def test_not_none_with_value(self):
        r = self.engine.evaluate_rule(
            self._rule("collateral is not None and collateral >= 100000"),
            {"collateral": 500000}
        )
        self.assertEqual(r.outcome, RuleOutcome.PASSED)

    def test_json_false_normalized(self):
        from core.rules_engine import DotDict
        r = self.engine.evaluate_rule(
            self._rule("external.flag == false"),
            {"external": DotDict({"flag": False})}
        )
        self.assertEqual(r.outcome, RuleOutcome.PASSED)

    def test_json_true_normalized(self):
        from core.rules_engine import DotDict
        r = self.engine.evaluate_rule(
            self._rule("external.active == true"),
            {"external": DotDict({"active": True})}
        )
        self.assertEqual(r.outcome, RuleOutcome.PASSED)

    def test_dot_dict_attribute_access(self):
        from core.rules_engine import DotDict
        d = DotDict({"score": 42, "nested": {"value": 99}})
        self.assertEqual(d.score, 42)
        self.assertEqual(d.nested.value, 99)

    def test_score_impact_zero_on_fail(self):
        r = self.engine.evaluate_rule(self._rule("age >= 21", score=25), {"age": 18})
        self.assertEqual(r.score_impact, 0)

    def test_score_impact_applied_on_pass(self):
        r = self.engine.evaluate_rule(self._rule("age >= 21", score=25), {"age": 30})
        self.assertEqual(r.score_impact, 25)

    def test_bad_expression_returns_failed_not_crash(self):
        r = self.engine.evaluate_rule(self._rule("this is not valid python !!!"), {})
        self.assertEqual(r.outcome, RuleOutcome.FAILED)
        self.assertIn("error", r.reason.lower())

    def test_injection_via_condition_blocked(self):
        r = self.engine.evaluate_rule(
            self._rule('__import__("os").system("echo hacked")'), {}
        )
        self.assertEqual(r.outcome, RuleOutcome.FAILED)

    def test_compute_score_sums_passed_rules(self):
        results = [
            self.engine.evaluate_rule(self._rule("age >= 21", score=10), {"age": 30}),
            self.engine.evaluate_rule(self._rule("age >= 50", score=5), {"age": 30}),
        ]
        total = self.engine.compute_score(results)
        self.assertEqual(total, 10)  # second rule fails

    def test_compute_max_score_excludes_mandatory(self):
        stage = {"rules": [
            {"rule_id": "r1", "condition": "True", "mandatory": True,  "score_impact": 100},
            {"rule_id": "r2", "condition": "True", "mandatory": False, "score_impact": 20},
        ]}
        max_s = self.engine.compute_max_score(stage)
        self.assertEqual(max_s, 20)  # mandatory rule excluded


# ─── TestMultiExternalContext ─────────────────────────────────────────────────

class TestMultiExternalContext(unittest.TestCase):
    """
    Verify that two external dependency stages don't overwrite each other's
    data in the context. Each stage's response must be stored under its own key.
    """

    def setUp(self):
        self.tmpdir = tempfile.mkdtemp()
        self.executor, self.sm, self.al = make_executor(os.path.join(self.tmpdir, "t.db"))
        self.config = ConfigLoader(CONFIG_DIR).get("loan_approval_v1")
        force_succeed()

    def tearDown(self):
        clear_force()
        shutil.rmtree(self.tmpdir, ignore_errors=True)

    def test_both_external_stages_run(self):
        r = self.executor.execute(WorkflowRequest("loan_approval_v1", GOOD_LOAN), self.config)
        stage_ids = [s.stage_id for s in r.stage_results]
        self.assertIn("credit_bureau_check", stage_ids)
        self.assertIn("fraud_check", stage_ids)

    def test_each_external_stage_has_its_own_response(self):
        r = self.executor.execute(WorkflowRequest("loan_approval_v1", GOOD_LOAN), self.config)
        credit = next(s for s in r.stage_results if s.stage_id == "credit_bureau_check")
        fraud  = next(s for s in r.stage_results if s.stage_id == "fraud_check")
        # Each stage should have captured a different provider's response
        self.assertIn("CreditBureau", credit.external_response.get("provider", ""))
        self.assertIn("FraudShield", fraud.external_response.get("provider", ""))

    def test_credit_response_differs_from_fraud_response(self):
        r = self.executor.execute(WorkflowRequest("loan_approval_v1", GOOD_LOAN), self.config)
        credit = next(s for s in r.stage_results if s.stage_id == "credit_bureau_check")
        fraud  = next(s for s in r.stage_results if s.stage_id == "fraud_check")
        self.assertNotEqual(credit.external_response, fraud.external_response)


# ─── TestVendorWorkflow ──────────────────────────────────────────────────────

class TestVendorWorkflow(unittest.TestCase):

    def setUp(self):
        self.tmpdir = tempfile.mkdtemp()
        self.executor, self.sm, self.al = make_executor(os.path.join(self.tmpdir, "t.db"))
        self.config = ConfigLoader(CONFIG_DIR).get("vendor_approval_v1")
        force_succeed()

    def tearDown(self):
        clear_force()
        shutil.rmtree(self.tmpdir, ignore_errors=True)

    def _good_vendor(self, vid="VENDOR001"):
        return {
            "vendor_id": vid,
            "company_name": "Acme Corp",
            "gstin": "27AAPFU0939F1ZV",   # exactly 15 chars
            "annual_turnover": 15000000.0,
            "years_in_business": 12,
            "category": "IT Services",
            "application_date": "2024-01-15",
            "iso_certified": True,
            "previous_contracts": 8,
            "num_employees": 200
        }

    def test_strong_vendor_approved(self):
        r = self.executor.execute(
            WorkflowRequest("vendor_approval_v1", self._good_vendor()), self.config
        )
        self.assertEqual(r.status, WorkflowStatus.APPROVED)

    def test_vendor_missing_required_field(self):
        payload = {k: v for k, v in self._good_vendor().items() if k != "gstin"}
        r = self.executor.execute(
            WorkflowRequest("vendor_approval_v1", payload), self.config
        )
        self.assertEqual(r.status, WorkflowStatus.REJECTED)
        self.assertIn("gstin", r.decision_reason)

    def test_vendor_invalid_gstin_rejected(self):
        r = self.executor.execute(
            WorkflowRequest("vendor_approval_v1",
                             {**self._good_vendor("V002"), "gstin": "TOOSHORT"}),
            self.config
        )
        self.assertEqual(r.status, WorkflowStatus.REJECTED)

    def test_vendor_too_new_rejected(self):
        r = self.executor.execute(
            WorkflowRequest("vendor_approval_v1",
                             {**self._good_vendor("V003"), "years_in_business": 1}),
            self.config
        )
        self.assertEqual(r.status, WorkflowStatus.REJECTED)

    def test_vendor_scoring_present(self):
        r = self.executor.execute(
            WorkflowRequest("vendor_approval_v1", self._good_vendor("V004")), self.config
        )
        self.assertIsNotNone(r.scoring)
        self.assertGreater(r.scoring.total_score, 0)

    def test_vendor_idempotency(self):
        v = self._good_vendor("V005")
        r1 = self.executor.execute(WorkflowRequest("vendor_approval_v1", v), self.config)
        r2 = self.executor.execute(WorkflowRequest("vendor_approval_v1", v), self.config)
        self.assertFalse(r1.is_duplicate)
        self.assertTrue(r2.is_duplicate)


# ─── TestRestAPI ─────────────────────────────────────────────────────────────

class TestRestAPI(unittest.TestCase):
    """Integration tests hitting the actual HTTP server on a random port."""

    server = None
    port = None
    server_thread = None

    @classmethod
    def setUpClass(cls):
        import socket
        from api.server import WorkflowHandler, init_db as api_init_db
        from http.server import HTTPServer

        cls.tmpdir = tempfile.mkdtemp()
        api_init_db(os.path.join(cls.tmpdir, "api_test.db"))
        force_succeed()

        # Pick a free port
        with socket.socket() as s:
            s.bind(("127.0.0.1", 0))
            cls.port = s.getsockname()[1]

        cls.server = HTTPServer(("127.0.0.1", cls.port), WorkflowHandler)
        cls.server_thread = threading.Thread(target=cls.server.serve_forever)
        cls.server_thread.daemon = True
        cls.server_thread.start()

    @classmethod
    def tearDownClass(cls):
        cls.server.shutdown()
        clear_force()
        shutil.rmtree(cls.tmpdir, ignore_errors=True)

    def _get(self, path):
        conn = http.client.HTTPConnection("127.0.0.1", self.port, timeout=5)
        conn.request("GET", path)
        resp = conn.getresponse()
        body = json.loads(resp.read())
        conn.close()
        return resp.status, body

    def _post(self, path, data):
        conn = http.client.HTTPConnection("127.0.0.1", self.port, timeout=5)
        body = json.dumps(data).encode()
        conn.request("POST", path, body, {"Content-Type": "application/json"})
        resp = conn.getresponse()
        result = json.loads(resp.read())
        conn.close()
        return resp.status, result

    def test_health_returns_200(self):
        status, body = self._get("/health")
        self.assertEqual(status, 200)
        self.assertEqual(body["status"], "ok")

    def test_health_includes_workflow_count(self):
        status, body = self._get("/health")
        self.assertIn("workflows_loaded", body)
        self.assertGreaterEqual(body["workflows_loaded"], 2)

    def test_list_workflows_returns_configs(self):
        status, body = self._get("/workflows")
        self.assertEqual(status, 200)
        self.assertIn("workflows", body)
        ids = [w["workflow_id"] for w in body["workflows"]]
        self.assertIn("loan_approval_v1", ids)

    def test_submit_valid_loan_request(self):
        status, body = self._post("/submit/loan_approval_v1", GOOD_LOAN)
        self.assertEqual(status, 200)
        self.assertIn("request_id", body)
        self.assertIn("status", body)
        self.assertIn("decision", body)

    def test_submit_invalid_workflow_returns_404(self):
        status, body = self._post("/submit/nonexistent_workflow", GOOD_LOAN)
        self.assertEqual(status, 404)
        self.assertIn("error", body)

    def test_submit_bad_json_returns_400(self):
        conn = http.client.HTTPConnection("127.0.0.1", self.port, timeout=5)
        conn.request("POST", "/submit/loan_approval_v1", b"not-json",
                     {"Content-Type": "application/json"})
        resp = conn.getresponse()
        conn.close()
        self.assertEqual(resp.status, 400)

    def test_get_request_by_id(self):
        _, submitted = self._post("/submit/loan_approval_v1",
                                   {**GOOD_LOAN, "applicant_id": "API_GET_TEST"})
        request_id = submitted["request_id"]
        status, body = self._get(f"/requests/{request_id}")
        self.assertEqual(status, 200)
        self.assertEqual(body["request_id"], request_id)

    def test_get_nonexistent_request_returns_404(self):
        status, body = self._get("/requests/nonexistent-id-xyz")
        self.assertEqual(status, 404)

    def test_audit_trail_endpoint(self):
        _, submitted = self._post("/submit/loan_approval_v1",
                                   {**GOOD_LOAN, "applicant_id": "API_AUDIT_TEST"})
        request_id = submitted["request_id"]
        status, body = self._get(f"/audit/{request_id}")
        self.assertEqual(status, 200)
        self.assertIn("audit_trail", body)
        self.assertGreater(body["event_count"], 0)

    def test_explain_endpoint_returns_text(self):
        _, submitted = self._post("/submit/loan_approval_v1",
                                   {**GOOD_LOAN, "applicant_id": "API_EXPLAIN_TEST"})
        request_id = submitted["request_id"]
        status, body = self._get(f"/explain/{request_id}")
        self.assertEqual(status, 200)
        self.assertIn("explanation_text", body)
        self.assertIn("DECISION EXPLANATION", body["explanation_text"])

    def test_explain_structured_section(self):
        _, submitted = self._post("/submit/loan_approval_v1",
                                   {**GOOD_LOAN, "applicant_id": "API_STRUCT_TEST"})
        request_id = submitted["request_id"]
        _, body = self._get(f"/explain/{request_id}")
        self.assertIn("structured", body)
        self.assertIn("decision", body["structured"])
        self.assertIn("status", body["structured"])
        self.assertIn("scoring", body["structured"])

    def test_list_requests_endpoint(self):
        _, _ = self._post("/submit/loan_approval_v1",
                           {**GOOD_LOAN, "applicant_id": "API_LIST_TEST"})
        status, body = self._get("/requests?workflow_id=loan_approval_v1&limit=10")
        self.assertEqual(status, 200)
        self.assertIn("requests", body)

    def test_history_endpoint(self):
        _, submitted = self._post("/submit/loan_approval_v1",
                                   {**GOOD_LOAN, "applicant_id": "API_HIST_TEST"})
        request_id = submitted["request_id"]
        status, body = self._get(f"/history/{request_id}")
        self.assertEqual(status, 200)
        self.assertIn("history", body)
        self.assertGreater(len(body["history"]), 0)

    def test_unknown_endpoint_returns_404(self):
        status, body = self._get("/totally/unknown/route")
        self.assertEqual(status, 404)


# ─── TestEdgeCases ───────────────────────────────────────────────────────────

class TestEdgeCases(unittest.TestCase):

    def setUp(self):
        self.tmpdir = tempfile.mkdtemp()
        self.executor, self.sm, self.al = make_executor(os.path.join(self.tmpdir, "t.db"))
        self.config = ConfigLoader(CONFIG_DIR).get("loan_approval_v1")
        force_succeed()

    def tearDown(self):
        clear_force()
        shutil.rmtree(self.tmpdir, ignore_errors=True)

    def test_exact_min_age_boundary_passes(self):
        r = self.executor.execute(
            WorkflowRequest("loan_approval_v1",
                             {**GOOD_LOAN, "applicant_id": "EDGE_AGE21", "age": 21}),
            self.config
        )
        self.assertNotIn("21 years", r.decision_reason)

    def test_one_year_below_min_age_fails(self):
        r = self.executor.execute(
            WorkflowRequest("loan_approval_v1",
                             {**GOOD_LOAN, "applicant_id": "EDGE_AGE20", "age": 20}),
            self.config
        )
        self.assertEqual(r.status, WorkflowStatus.REJECTED)

    def test_exact_max_age_boundary_passes(self):
        r = self.executor.execute(
            WorkflowRequest("loan_approval_v1",
                             {**GOOD_LOAN, "applicant_id": "EDGE_AGE65", "age": 65}),
            self.config
        )
        # Should not be rejected for age
        if r.status == WorkflowStatus.REJECTED:
            self.assertNotIn("65 years", r.decision_reason)

    def test_result_total_duration_is_positive(self):
        r = self.executor.execute(WorkflowRequest("loan_approval_v1", GOOD_LOAN), self.config)
        self.assertGreater(r.total_duration_ms, 0)

    def test_request_id_is_uuid_format(self):
        import uuid
        req = WorkflowRequest("loan_approval_v1", GOOD_LOAN)
        try:
            uuid.UUID(req.request_id)
        except ValueError:
            self.fail(f"request_id '{req.request_id}' is not a valid UUID")

    def test_empty_payload_rejected_gracefully(self):
        r = self.executor.execute(
            WorkflowRequest("loan_approval_v1", {}), self.config
        )
        self.assertEqual(r.status, WorkflowStatus.REJECTED)
        self.assertIn("Schema validation failed", r.decision_reason)

    def test_stage_duration_recorded_in_ms(self):
        r = self.executor.execute(WorkflowRequest("loan_approval_v1", GOOD_LOAN), self.config)
        for stage in r.stage_results:
            self.assertGreaterEqual(stage.duration_ms, 0)


if __name__ == "__main__":
    print("=" * 65)
    print("  Workflow Decision Platform — Full Test Suite")
    print("=" * 65)
    loader = unittest.TestLoader()
    suite = loader.loadTestsFromModule(sys.modules[__name__])
    runner = unittest.TextTestRunner(verbosity=2)
    result = runner.run(suite)
    sys.exit(0 if result.wasSuccessful() else 1)
