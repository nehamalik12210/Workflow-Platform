"""
models.py - Core data models for the Workflow Decision Platform
All models are pure Python dataclasses with no external dependencies.
"""

import uuid
import hashlib
import json
from dataclasses import dataclass, field, asdict
from datetime import datetime
from enum import Enum
from typing import Any, Optional


# ─────────────────────────────────────────────
# Enums
# ─────────────────────────────────────────────

class WorkflowStatus(str, Enum):
    PENDING    = "pending"
    IN_PROGRESS = "in_progress"
    APPROVED   = "approved"
    REJECTED   = "rejected"
    MANUAL_REVIEW = "manual_review"
    RETRYING   = "retrying"
    FAILED     = "failed"


class StageStatus(str, Enum):
    NOT_STARTED = "not_started"
    RUNNING     = "running"
    PASSED      = "passed"
    FAILED      = "failed"
    SKIPPED     = "skipped"
    RETRYING    = "retrying"


class RuleOutcome(str, Enum):
    PASSED  = "passed"
    FAILED  = "failed"
    SKIPPED = "skipped"


class DecisionType(str, Enum):
    AUTO_APPROVED  = "auto_approved"
    AUTO_REJECTED  = "auto_rejected"
    SCORE_APPROVED = "score_approved"
    SCORE_REJECTED = "score_rejected"
    MANUAL_REVIEW  = "manual_review"
    SYSTEM_ERROR   = "system_error"


# ─────────────────────────────────────────────
# Rule & Stage Evaluation Results
# ─────────────────────────────────────────────

@dataclass
class RuleResult:
    rule_id: str
    rule_name: str
    outcome: RuleOutcome
    score_impact: float
    mandatory: bool
    condition: str
    reason: str = ""
    evaluated_at: str = field(default_factory=lambda: datetime.utcnow().isoformat())

    def to_dict(self) -> dict:
        return asdict(self)


@dataclass
class StageResult:
    stage_id: str
    stage_name: str
    stage_type: str
    status: StageStatus
    order: int
    rule_results: list = field(default_factory=list)
    retry_count: int = 0
    error_message: str = ""
    duration_ms: float = 0.0
    started_at: str = ""
    completed_at: str = ""
    external_response: dict = field(default_factory=dict)

    def to_dict(self) -> dict:
        d = asdict(self)
        d["rule_results"] = [r.to_dict() if hasattr(r, "to_dict") else r for r in self.rule_results]
        return d


@dataclass
class ScoringSummary:
    total_score: float
    max_possible_score: float
    score_percentage: float
    pass_threshold: float
    auto_approve_threshold: float
    auto_reject_threshold: float
    scoring_band: str  # "excellent", "good", "fair", "poor"
    contributing_rules: list = field(default_factory=list)

    def to_dict(self) -> dict:
        return asdict(self)


# ─────────────────────────────────────────────
# Main Workflow Request/Response
# ─────────────────────────────────────────────

@dataclass
class WorkflowRequest:
    workflow_id: str
    payload: dict
    request_id: str = field(default_factory=lambda: str(uuid.uuid4()))
    submitted_at: str = field(default_factory=lambda: datetime.utcnow().isoformat())
    idempotency_key: str = ""

    def __post_init__(self):
        if not self.idempotency_key:
            self.idempotency_key = self._compute_idempotency_key()

    def _compute_idempotency_key(self) -> str:
        raw = json.dumps(self.payload, sort_keys=True)
        return hashlib.sha256(raw.encode()).hexdigest()[:32]

    def compute_idempotency_key(self, fields: list) -> str:
        key_data = {k: self.payload.get(k) for k in fields if k in self.payload}
        raw = json.dumps(key_data, sort_keys=True)
        return hashlib.sha256(raw.encode()).hexdigest()[:32]

    def to_dict(self) -> dict:
        return {
            "request_id": self.request_id,
            "workflow_id": self.workflow_id,
            "submitted_at": self.submitted_at,
            "idempotency_key": self.idempotency_key,
            "payload": self.payload
        }


@dataclass
class WorkflowResult:
    request_id: str
    workflow_id: str
    workflow_name: str
    status: WorkflowStatus
    decision: DecisionType
    decision_reason: str
    scoring: Optional[ScoringSummary]
    stage_results: list = field(default_factory=list)
    started_at: str = field(default_factory=lambda: datetime.utcnow().isoformat())
    completed_at: str = ""
    total_duration_ms: float = 0.0
    is_duplicate: bool = False
    original_request_id: str = ""
    metadata: dict = field(default_factory=dict)

    def to_dict(self) -> dict:
        return {
            "request_id": self.request_id,
            "workflow_id": self.workflow_id,
            "workflow_name": self.workflow_name,
            "status": self.status.value if isinstance(self.status, WorkflowStatus) else self.status,
            "decision": self.decision.value if isinstance(self.decision, DecisionType) else self.decision,
            "decision_reason": self.decision_reason,
            "is_duplicate": self.is_duplicate,
            "original_request_id": self.original_request_id,
            "scoring": self.scoring.to_dict() if self.scoring else None,
            "stage_results": [s.to_dict() if hasattr(s, "to_dict") else s for s in self.stage_results],
            "started_at": self.started_at,
            "completed_at": self.completed_at,
            "total_duration_ms": self.total_duration_ms,
            "metadata": self.metadata
        }


# ─────────────────────────────────────────────
# Audit Log Entry
# ─────────────────────────────────────────────

@dataclass
class AuditEntry:
    audit_id: str = field(default_factory=lambda: str(uuid.uuid4()))
    request_id: str = ""
    workflow_id: str = ""
    event_type: str = ""      # stage_started, rule_evaluated, decision_made, retry_attempted, etc.
    stage_id: str = ""
    rule_id: str = ""
    old_status: str = ""
    new_status: str = ""
    details: dict = field(default_factory=dict)
    timestamp: str = field(default_factory=lambda: datetime.utcnow().isoformat())
    actor: str = "system"

    def to_dict(self) -> dict:
        return asdict(self)
