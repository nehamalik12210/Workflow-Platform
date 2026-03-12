"""
workflow_executor.py - Orchestrates workflow stage execution.
Handles: stage sequencing, retries, external deps, scoring, decisions, audit.

Architecture notes:
- Each external dependency response is stored under its own key in context
  (e.g. context["credit_bureau"], context["fraud"]) — not overwritten.
- Scoring bands are computed relative to pass/auto-approve thresholds,
  not as a raw percentage of max possible score.
- No dead code; json imported at module level.
"""

import json
import time
import uuid
from datetime import datetime

import sys
import os
sys.path.insert(0, os.path.dirname(os.path.dirname(__file__)))

from models.models import (
    WorkflowRequest, WorkflowResult, StageResult, ScoringSummary,
    WorkflowStatus, StageStatus, RuleOutcome, DecisionType
)
from core.rules_engine import RulesEngine
from core.external_deps import ExternalDependencySimulator, ExternalDependencyError
from core.state_manager import StateManager, AuditLogger


class WorkflowExecutor:

    def __init__(self, state_manager: StateManager, audit_logger: AuditLogger):
        self.state = state_manager
        self.audit = audit_logger
        self.rules_engine = RulesEngine()
        self.ext_deps = ExternalDependencySimulator()

    def execute(self, request: WorkflowRequest, config) -> WorkflowResult:
        start_time = time.time()

        # ── 1. Idempotency Check ────────────────────────────────────────────
        idem_key = request.compute_idempotency_key(config.idempotency_key_fields)
        existing = self.state.check_duplicate(config.workflow_id, idem_key)
        if existing and existing.get("result"):
            raw = existing["result"]
            if isinstance(raw, str):
                raw = json.loads(raw)
            result = dict(raw)
            result["is_duplicate"] = True
            result["original_request_id"] = existing["request_id"]
            # Log on original request_id so duplicate events appear in its audit trail
            self.audit.log(
                str(uuid.uuid4()), existing["request_id"], config.workflow_id,
                "duplicate_detected",
                details={"duplicate_request_id": request.request_id,
                         "original_request_id": existing["request_id"]}
            )
            return self._dict_to_result(result)

        # ── 2. Persist & start ──────────────────────────────────────────────
        self.state.save_request(
            request.request_id, config.workflow_id, idem_key, request.payload
        )
        self.state.update_status(
            request.request_id, config.workflow_id,
            "in_progress", "pending", "Workflow started"
        )
        self.audit.log(
            str(uuid.uuid4()), request.request_id, config.workflow_id,
            "workflow_started", details={"workflow_name": config.name}
        )

        # ── 3. Validate Input Schema ────────────────────────────────────────
        validation_errors = self._validate_schema(request.payload, config.input_schema)
        if validation_errors:
            return self._finish(
                request, config, WorkflowStatus.REJECTED, DecisionType.AUTO_REJECTED,
                f"Schema validation failed: {'; '.join(validation_errors)}",
                [], None, start_time
            )

        # ── 4. Execute Stages ───────────────────────────────────────────────
        stage_results = []
        # context holds payload fields + per-dependency external results + running score
        # External results stored as context["ext:<dep_name>"] to avoid key collisions
        context = dict(request.payload)
        context["scoring"] = {"total_score": 0}
        total_score = 0.0
        max_possible_score = 0.0
        scoring_rules_hit = []

        for stage in config.stages:
            stage_start = time.time()
            s_id = stage["stage_id"]
            s_type = stage["type"]

            self.audit.log(
                str(uuid.uuid4()), request.request_id, config.workflow_id,
                "stage_started", stage_id=s_id,
                details={"stage_name": stage["name"], "stage_type": s_type}
            )

            # ── External dependency stage ───────────────────────────────────
            if s_type == "external_dependency":
                sr, ext_response, outcome = self._run_external_stage(
                    stage, request, config, context, stage_start
                )
                stage_results.append(sr)

                if outcome == "reject":
                    return self._finish(
                        request, config, WorkflowStatus.REJECTED,
                        DecisionType.AUTO_REJECTED,
                        self._first_failure_reason(sr.rule_results),
                        stage_results, None, start_time
                    )
                elif outcome == "manual_review":
                    return self._finish(
                        request, config, WorkflowStatus.MANUAL_REVIEW,
                        DecisionType.MANUAL_REVIEW,
                        f"Stage '{stage['name']}' requires manual review after retries exhausted",
                        stage_results, None, start_time
                    )
                elif outcome == "passed":
                    # FIX: Store each dependency result under its own namespaced key
                    # so multiple external stages never overwrite each other.
                    dep_name = stage["dependency"]
                    context[f"ext_{dep_name}"] = ext_response
                    # Also keep "external" pointing to the most recent response
                    # for backwards-compatible single-dep workflows
                    context["external"] = ext_response

            # ── Rules evaluation stage ──────────────────────────────────────
            elif s_type == "rules_evaluation":
                rule_results = self.rules_engine.evaluate_stage_rules(stage, context)
                mandatory_fails = self.rules_engine.check_mandatory_failures(rule_results)
                status = StageStatus.PASSED if not mandatory_fails else StageStatus.FAILED
                duration = (time.time() - stage_start) * 1000
                sr = StageResult(
                    stage_id=s_id, stage_name=stage["name"], stage_type=s_type,
                    status=status, order=stage["order"], rule_results=rule_results,
                    duration_ms=round(duration, 2),
                    started_at=datetime.utcnow().isoformat(),
                    completed_at=datetime.utcnow().isoformat()
                )
                stage_results.append(sr)
                self._log_rules(request.request_id, config.workflow_id, s_id, rule_results)

                if mandatory_fails:
                    return self._finish(
                        request, config, WorkflowStatus.REJECTED,
                        DecisionType.AUTO_REJECTED, mandatory_fails[0].reason,
                        stage_results, None, start_time
                    )

            # ── Scoring stage ───────────────────────────────────────────────
            elif s_type == "scoring":
                rule_results = self.rules_engine.evaluate_stage_rules(stage, context)
                stage_score = self.rules_engine.compute_score(rule_results)
                stage_max = self.rules_engine.compute_max_score(stage)
                total_score += stage_score
                max_possible_score += stage_max
                context["scoring"] = {"total_score": total_score}
                scoring_rules_hit.extend(
                    r for r in rule_results if r.outcome == RuleOutcome.PASSED
                )

                duration = (time.time() - stage_start) * 1000
                # Scoring stage only fails if score hits the auto-reject floor
                sr = StageResult(
                    stage_id=s_id, stage_name=stage["name"], stage_type=s_type,
                    status=StageStatus.PASSED, order=stage["order"],
                    rule_results=rule_results, duration_ms=round(duration, 2),
                    started_at=datetime.utcnow().isoformat(),
                    completed_at=datetime.utcnow().isoformat()
                )
                stage_results.append(sr)
                self._log_rules(request.request_id, config.workflow_id, s_id, rule_results)

                if config.is_scoring_enabled() and stage_max > 0:
                    if total_score <= config.get_auto_reject_threshold():
                        scoring = self._build_scoring(
                            total_score, max_possible_score, config, scoring_rules_hit
                        )
                        return self._finish(
                            request, config, WorkflowStatus.REJECTED,
                            DecisionType.AUTO_REJECTED,
                            f"Score {total_score:.1f} is below auto-reject threshold "
                            f"({config.get_auto_reject_threshold()})",
                            stage_results, scoring, start_time
                        )

            # ── Final decision stage ────────────────────────────────────────
            elif s_type == "decision":
                rule_results = self.rules_engine.evaluate_stage_rules(stage, context)
                mandatory_fails = self.rules_engine.check_mandatory_failures(rule_results)
                duration = (time.time() - stage_start) * 1000
                sr = StageResult(
                    stage_id=s_id, stage_name=stage["name"], stage_type=s_type,
                    status=StageStatus.PASSED if not mandatory_fails else StageStatus.FAILED,
                    order=stage["order"], rule_results=rule_results,
                    duration_ms=round(duration, 2),
                    started_at=datetime.utcnow().isoformat(),
                    completed_at=datetime.utcnow().isoformat()
                )
                stage_results.append(sr)
                self._log_rules(request.request_id, config.workflow_id, s_id, rule_results)

            self.audit.log(
                str(uuid.uuid4()), request.request_id, config.workflow_id,
                "stage_completed", stage_id=s_id,
                details={"status": sr.status.value}
            )

        # ── 5. Final Scoring Decision ───────────────────────────────────────
        if config.is_scoring_enabled() and max_possible_score > 0:
            scoring = self._build_scoring(
                total_score, max_possible_score, config, scoring_rules_hit
            )
            if total_score >= config.get_auto_approve_threshold():
                decision_type = DecisionType.AUTO_APPROVED
                reason = (
                    f"Score {total_score:.1f}/{max_possible_score:.0f} pts "
                    f"exceeds auto-approve threshold ({config.get_auto_approve_threshold()} pts)"
                )
                status = WorkflowStatus.APPROVED
            elif total_score >= config.get_pass_threshold():
                decision_type = DecisionType.SCORE_APPROVED
                reason = (
                    f"Score {total_score:.1f}/{max_possible_score:.0f} pts "
                    f"meets approval threshold ({config.get_pass_threshold()} pts)"
                )
                status = WorkflowStatus.APPROVED
            else:
                decision_type = DecisionType.SCORE_REJECTED
                reason = (
                    f"Score {total_score:.1f}/{max_possible_score:.0f} pts "
                    f"below approval threshold ({config.get_pass_threshold()} pts)"
                )
                status = WorkflowStatus.REJECTED
        else:
            scoring = None
            decision_type = DecisionType.AUTO_APPROVED
            reason = "All mandatory checks passed"
            status = WorkflowStatus.APPROVED

        return self._finish(
            request, config, status, decision_type, reason,
            stage_results, scoring, start_time
        )

    # ── Helpers ─────────────────────────────────────────────────────────────

    def _run_external_stage(self, stage, request, config, context, stage_start):
        dep_name = stage["dependency"]
        max_retries = stage.get("max_retries", 3)
        retry_delay = stage.get("retry_delay_seconds", 2)
        on_retry_exhausted = stage.get("on_retry_exhausted", "manual_review")
        retry_count = 0
        ext_response = {}

        while retry_count <= max_retries:
            try:
                ext_response = self.ext_deps.call(dep_name, request.payload)
                break
            except ExternalDependencyError as e:
                retry_count += 1
                self.audit.log(
                    str(uuid.uuid4()), request.request_id, config.workflow_id,
                    "retry_attempted", stage_id=stage["stage_id"],
                    details={
                        "attempt": retry_count, "max_retries": max_retries,
                        "error": str(e), "dependency": dep_name
                    }
                )
                if retry_count > max_retries:
                    duration = (time.time() - stage_start) * 1000
                    sr = StageResult(
                        stage_id=stage["stage_id"], stage_name=stage["name"],
                        stage_type=stage["type"], status=StageStatus.FAILED,
                        order=stage["order"], retry_count=retry_count,
                        error_message=str(e), duration_ms=round(duration, 2),
                        started_at=datetime.utcnow().isoformat(),
                        completed_at=datetime.utcnow().isoformat()
                    )
                    return sr, {}, on_retry_exhausted
                time.sleep(retry_delay * (2 ** (retry_count - 1)))  # exponential backoff

        # Build a context that includes the fresh external response for rule evaluation
        eval_context = dict(context)
        eval_context["external"] = ext_response
        # Also expose under dep-specific key for multi-dep rules
        eval_context[f"ext_{dep_name}"] = ext_response

        rule_results = self.rules_engine.evaluate_stage_rules(stage, eval_context)
        mandatory_fails = self.rules_engine.check_mandatory_failures(rule_results)

        duration = (time.time() - stage_start) * 1000
        sr = StageResult(
            stage_id=stage["stage_id"], stage_name=stage["name"],
            stage_type=stage["type"],
            status=StageStatus.PASSED if not mandatory_fails else StageStatus.FAILED,
            order=stage["order"], rule_results=rule_results, retry_count=retry_count,
            external_response=ext_response, duration_ms=round(duration, 2),
            started_at=datetime.utcnow().isoformat(),
            completed_at=datetime.utcnow().isoformat()
        )
        self._log_rules(
            request.request_id, config.workflow_id, stage["stage_id"], rule_results
        )

        if mandatory_fails:
            return sr, ext_response, "reject"
        return sr, ext_response, "passed"

    def _validate_schema(self, payload: dict, schema: dict) -> list:
        errors = []
        required = schema.get("required", [])
        types = schema.get("types", {})
        for field in required:
            if field not in payload:
                errors.append(f"Missing required field: '{field}'")
            elif field in types:
                expected = types[field]
                val = payload[field]
                type_map = {
                    "string": str,
                    "integer": int,
                    "float": (int, float),
                    "boolean": bool
                }
                if expected in type_map and not isinstance(val, type_map[expected]):
                    errors.append(
                        f"Field '{field}' must be {expected}, got {type(val).__name__}"
                    )
        return errors

    def _build_scoring(self, total, max_score, config, rules_hit) -> ScoringSummary:
        """
        Scoring band is relative to thresholds — not raw percentage of max possible score.
        This ensures a score above auto_approve always shows 'excellent', etc.
        Band scale:
          excellent  → score >= auto_approve_threshold
          good       → score >= pass_threshold
          fair       → score >= pass_threshold * 0.6
          poor       → below that
        """
        auto_approve = config.get_auto_approve_threshold()
        pass_thresh  = config.get_pass_threshold()

        if total >= auto_approve:
            band = "excellent"
        elif total >= pass_thresh:
            band = "good"
        elif total >= pass_thresh * 0.6:
            band = "fair"
        else:
            band = "poor"

        pct = (total / max_score * 100) if max_score > 0 else 0

        return ScoringSummary(
            total_score=round(total, 2),
            max_possible_score=round(max_score, 2),
            score_percentage=round(pct, 2),
            pass_threshold=pass_thresh,
            auto_approve_threshold=auto_approve,
            auto_reject_threshold=config.get_auto_reject_threshold(),
            scoring_band=band,
            contributing_rules=[
                {"rule_id": r.rule_id, "rule_name": r.rule_name, "score": r.score_impact}
                for r in rules_hit
            ]
        )

    def _finish(self, request, config, status, decision_type, reason,
                stage_results, scoring, start_time) -> WorkflowResult:
        completed_at = datetime.utcnow().isoformat()
        duration = round((time.time() - start_time) * 1000, 2)

        result = WorkflowResult(
            request_id=request.request_id,
            workflow_id=config.workflow_id,
            workflow_name=config.name,
            status=status,
            decision=decision_type,
            decision_reason=reason,
            scoring=scoring,
            stage_results=stage_results,
            started_at=request.submitted_at,
            completed_at=completed_at,
            total_duration_ms=duration
        )

        self.state.update_status(
            request.request_id, config.workflow_id,
            status.value, "in_progress", reason
        )
        self.state.save_result(request.request_id, result.to_dict())
        self.audit.log(
            str(uuid.uuid4()), request.request_id, config.workflow_id,
            "workflow_completed", new_status=status.value,
            details={
                "decision": decision_type.value,
                "reason": reason,
                "duration_ms": duration
            }
        )
        return result

    def _log_rules(self, request_id, workflow_id, stage_id, rule_results):
        for r in rule_results:
            self.audit.log(
                str(uuid.uuid4()), request_id, workflow_id,
                "rule_evaluated", stage_id=stage_id, rule_id=r.rule_id,
                new_status=r.outcome.value,
                details={"score_impact": r.score_impact, "reason": r.reason}
            )

    def _first_failure_reason(self, rule_results) -> str:
        for r in rule_results:
            if r.outcome == RuleOutcome.FAILED and r.mandatory:
                return r.reason
        return "Stage failed"

    def _dict_to_result(self, d: dict) -> WorkflowResult:
        return WorkflowResult(
            request_id=d.get("request_id", ""),
            workflow_id=d.get("workflow_id", ""),
            workflow_name=d.get("workflow_name", ""),
            status=WorkflowStatus(d.get("status", "failed")),
            decision=DecisionType(d.get("decision", "system_error")),
            decision_reason=d.get("decision_reason", ""),
            scoring=None,
            stage_results=d.get("stage_results", []),
            started_at=d.get("started_at", ""),
            completed_at=d.get("completed_at", ""),
            total_duration_ms=d.get("total_duration_ms", 0),
            is_duplicate=d.get("is_duplicate", False),
            original_request_id=d.get("original_request_id", "")
        )
