"""
external_deps.py - Simulates external dependency calls (credit bureau, fraud API, compliance).
Includes configurable failure simulation for testing retry logic.
"""

import random
import time
import hashlib


class ExternalDependencySimulator:
    """
    Simulates external APIs with realistic responses and configurable failure rates.
    In production, replace each method with actual HTTP calls.
    """

    # Failure simulation config — can be toggled for testing
    FAILURE_RATES = {
        "credit_bureau_api": 0.20,    # 20% failure rate
        "fraud_detection_api": 0.15,  # 15% failure rate
        "compliance_api": 0.10,       # 10% failure rate
    }

    # Force-fail mode for testing (set externally)
    force_fail = {}    # {"credit_bureau_api": True}
    force_succeed = {} # {"fraud_detection_api": True}

    def call(self, dependency_name: str, payload: dict) -> dict:
        """
        Route to the appropriate dependency handler.
        Raises ExternalDependencyError on failure to trigger retry logic.
        """
        # Simulate network latency
        time.sleep(random.uniform(0.05, 0.2))

        # Force fail for testing
        if self.force_fail.get(dependency_name):
            raise ExternalDependencyError(dependency_name, "Forced failure for testing")

        # Simulate random failures
        if not self.force_succeed.get(dependency_name):
            failure_rate = self.FAILURE_RATES.get(dependency_name, 0.1)
            if random.random() < failure_rate:
                raise ExternalDependencyError(dependency_name, "Service temporarily unavailable (503)")

        handlers = {
            "credit_bureau_api": self._credit_bureau,
            "fraud_detection_api": self._fraud_detection,
            "compliance_api": self._compliance_check,
        }

        handler = handlers.get(dependency_name)
        if not handler:
            raise ExternalDependencyError(dependency_name, f"Unknown dependency: {dependency_name}")

        return handler(payload)

    def _credit_bureau(self, payload: dict) -> dict:
        """Simulates a credit bureau API response."""
        applicant_id = payload.get("applicant_id", "")
        credit_score = payload.get("credit_score", 650)

        # Deterministic based on applicant_id for reproducibility
        seed = int(hashlib.md5(applicant_id.encode()).hexdigest()[:8], 16)
        has_default = (seed % 10) < 2  # ~20% chance of default

        return {
            "provider": "CreditBureau India (Simulated)",
            "applicant_id": applicant_id,
            "credit_score_verified": credit_score,
            "has_active_default": has_default,
            "total_open_accounts": (seed % 5) + 1,
            "oldest_account_years": (seed % 10) + 1,
            "payment_history_score": min(100, 60 + credit_score // 15),
            "enquiries_last_6_months": seed % 4,
            "verified_at": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())
        }

    def _fraud_detection(self, payload: dict) -> dict:
        """Simulates a fraud detection API response."""
        applicant_id = payload.get("applicant_id", "")
        seed = int(hashlib.md5(f"fraud_{applicant_id}".encode()).hexdigest()[:8], 16)

        fraud_score = seed % 100
        is_blacklisted = (seed % 20) == 0  # 5% blacklisted

        return {
            "provider": "FraudShield API (Simulated)",
            "applicant_id": applicant_id,
            "fraud_risk_score": fraud_score,
            "is_blacklisted": is_blacklisted,
            "risk_category": "HIGH" if fraud_score > 70 else "MEDIUM" if fraud_score > 30 else "LOW",
            "watchlist_match": is_blacklisted,
            "ip_risk_score": (seed % 50),
            "device_fingerprint_match": True,
            "checked_at": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())
        }

    def _compliance_check(self, payload: dict) -> dict:
        """Simulates a compliance/legal check API."""
        vendor_id = payload.get("vendor_id", payload.get("applicant_id", ""))
        seed = int(hashlib.md5(f"comp_{vendor_id}".encode()).hexdigest()[:8], 16)

        return {
            "provider": "ComplianceCheck API (Simulated)",
            "entity_id": vendor_id,
            "active_litigation": (seed % 15) == 0,  # ~7% have litigation
            "regulatory_violations": (seed % 20) == 0,
            "gst_compliant": True,
            "tax_defaulter": False,
            "checked_at": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())
        }


class ExternalDependencyError(Exception):
    def __init__(self, dependency: str, message: str):
        self.dependency = dependency
        self.message = message
        super().__init__(f"[{dependency}] {message}")
