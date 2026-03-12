"""
rules_engine.py - Evaluates business rules against a context dict.
Supports: field comparisons, arithmetic, membership tests, boolean logic,
          external dependency results, and scoring accumulation.
"""

import re
import operator
from typing import Any
from models.models import RuleResult, RuleOutcome


class RulesEngine:
    """
    Safe expression evaluator for business rules.
    Expressions are written in a restricted Python-like syntax.
    """

    SAFE_OPS = {
        "and": operator.and_,
        "or": operator.or_,
    }

    def evaluate_rule(self, rule: dict, context: dict) -> RuleResult:
        condition = rule.get("condition", "true")
        rule_id = rule["rule_id"]
        rule_name = rule["name"]
        score_impact = rule.get("score_impact", 0)
        mandatory = rule.get("mandatory", False)
        rejection_reason = rule.get("rejection_reason", "")

        try:
            passed = self._eval(condition, context)
            outcome = RuleOutcome.PASSED if passed else RuleOutcome.FAILED
            reason = "" if passed else (rejection_reason or f"Condition not met: {condition}")
        except Exception as e:
            outcome = RuleOutcome.FAILED
            reason = f"Rule evaluation error: {str(e)}"
            passed = False

        return RuleResult(
            rule_id=rule_id,
            rule_name=rule_name,
            outcome=outcome,
            score_impact=score_impact if passed else 0,
            mandatory=mandatory,
            condition=condition,
            reason=reason
        )

    def _eval(self, expression: str, context: dict) -> bool:
        """
        Evaluate expression against context using restricted exec.
        Only safe built-ins are allowed.
        """
        safe_builtins = {
            "True": True, "False": False, "None": None,
            "len": len, "int": int, "float": float, "str": str,
            "abs": abs, "round": round, "min": min, "max": max,
            "bool": bool,
        }

        # Flatten context for evaluation
        eval_context = {**safe_builtins}

        for k, v in context.items():
            if isinstance(v, dict):
                eval_context[k] = DotDict(v)
            else:
                eval_context[k] = v

        # Normalize JSON-style literals to Python
        expression = (expression
                      .replace(" is not None", " != '__NONE_SENTINEL__'")
                      .replace(" is None", " == '__NONE_SENTINEL__'")
                      .replace("== false", "== False")
                      .replace("== true", "== True")
                      .replace("== null", "== '__NONE_SENTINEL__'")
                      .replace("!= false", "!= False")
                      .replace("!= true", "!= True"))

        # Replace sentinel in context
        for k, v in list(eval_context.items()):
            if v is None:
                eval_context[k] = "__NONE_SENTINEL__"

        try:
            result = eval(expression, {"__builtins__": {}}, eval_context)
            return bool(result)
        except Exception as e:
            raise ValueError(f"Cannot evaluate '{expression}': {e}")

    def evaluate_stage_rules(self, stage: dict, context: dict) -> list:
        """Evaluate all rules in a stage and return list of RuleResult."""
        results = []
        for rule in stage.get("rules", []):
            result = self.evaluate_rule(rule, context)
            results.append(result)
        return results

    def check_mandatory_failures(self, rule_results: list) -> list:
        """Return list of failed mandatory rules."""
        return [
            r for r in rule_results
            if r.mandatory and r.outcome == RuleOutcome.FAILED
        ]

    def compute_score(self, rule_results: list) -> float:
        """Sum up score_impact from all passed rules."""
        return sum(r.score_impact for r in rule_results if r.outcome == RuleOutcome.PASSED)

    def compute_max_score(self, stage: dict) -> float:
        """Compute the maximum possible score for a stage."""
        return sum(r.get("score_impact", 0) for r in stage.get("rules", []) if not r.get("mandatory", False))


class DotDict:
    """Wrapper allowing dict values to be accessed via attribute notation."""
    def __init__(self, d: dict):
        self._d = d
    def __getattr__(self, key):
        if key.startswith("_"):
            return super().__getattribute__(key)
        val = self._d.get(key)
        if isinstance(val, dict):
            return DotDict(val)
        return val
    def __eq__(self, other):
        return self._d == other
    def __repr__(self):
        return f"DotDict({self._d})"
