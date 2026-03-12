"""
config_loader.py - Loads and validates workflow configuration files.
Supports hot-reload: configs are re-read if the file changes since last load.
Validates required fields and legal enum values on load — fails fast on bad config.
"""

import json
import os
from typing import Optional

# Legal values for stage fields — validated at load time
VALID_STAGE_TYPES = {"rules_evaluation", "external_dependency", "scoring", "decision"}
VALID_ON_FAILURE  = {"reject", "retry", "manual_review", "continue"}


class ConfigValidationError(Exception):
    pass


class WorkflowConfig:
    def __init__(self, raw: dict):
        self.raw = raw
        self.workflow_id: str = raw["workflow_id"]
        self.name: str = raw["name"]
        self.version: str = raw.get("version", "1.0")
        self.description: str = raw.get("description", "")
        self.idempotency_key_fields: list = raw.get("idempotency_key_fields", [])
        self.scoring_config: dict = raw.get("scoring", {"enabled": False})
        self.input_schema: dict = raw.get("input_schema", {})
        self.stages: list = sorted(raw.get("stages", []), key=lambda s: s["order"])
        self.notifications: dict = raw.get("notifications", {})
        self._validate()

    def _validate(self):
        """Validate config structure at load time — fail fast on bad config."""
        if not self.workflow_id:
            raise ConfigValidationError("workflow_id is required")
        if not self.name:
            raise ConfigValidationError("name is required")
        if not self.stages:
            raise ConfigValidationError(f"[{self.workflow_id}] must have at least one stage")

        seen_ids = set()
        for stage in self.stages:
            sid = stage.get("stage_id", "")
            if not sid:
                raise ConfigValidationError(f"[{self.workflow_id}] stage missing stage_id")
            if sid in seen_ids:
                raise ConfigValidationError(f"[{self.workflow_id}] duplicate stage_id: {sid}")
            seen_ids.add(sid)

            stype = stage.get("type", "")
            if stype not in VALID_STAGE_TYPES:
                raise ConfigValidationError(
                    f"[{self.workflow_id}/{sid}] unknown stage type '{stype}'. "
                    f"Valid: {VALID_STAGE_TYPES}"
                )

            on_fail = stage.get("on_failure", "")
            if on_fail and on_fail not in VALID_ON_FAILURE:
                raise ConfigValidationError(
                    f"[{self.workflow_id}/{sid}] unknown on_failure value '{on_fail}'. "
                    f"Valid: {VALID_ON_FAILURE}"
                )

            if stype == "external_dependency" and not stage.get("dependency"):
                raise ConfigValidationError(
                    f"[{self.workflow_id}/{sid}] external_dependency stage must set 'dependency'"
                )

            for rule in stage.get("rules", []):
                if not rule.get("rule_id"):
                    raise ConfigValidationError(
                        f"[{self.workflow_id}/{sid}] rule missing rule_id"
                    )
                if not rule.get("condition"):
                    raise ConfigValidationError(
                        f"[{self.workflow_id}/{sid}/{rule.get('rule_id')}] rule missing condition"
                    )

    def get_stage(self, stage_id: str) -> Optional[dict]:
        for stage in self.stages:
            if stage["stage_id"] == stage_id:
                return stage
        return None

    def is_scoring_enabled(self) -> bool:
        return self.scoring_config.get("enabled", False)

    def get_pass_threshold(self) -> float:
        return self.scoring_config.get("pass_threshold", 60)

    def get_auto_approve_threshold(self) -> float:
        return self.scoring_config.get("auto_approve_threshold", 80)

    def get_auto_reject_threshold(self) -> float:
        return self.scoring_config.get("auto_reject_threshold", 30)

    def to_summary(self) -> dict:
        return {
            "workflow_id": self.workflow_id,
            "name": self.name,
            "version": self.version,
            "description": self.description,
            "stage_count": len(self.stages),
            "scoring_enabled": self.is_scoring_enabled(),
            "stages": [
                {
                    "stage_id": s["stage_id"],
                    "name": s["name"],
                    "type": s["type"],
                    "order": s["order"],
                    "rule_count": len(s.get("rules", []))
                }
                for s in self.stages
            ]
        }


class ConfigLoader:
    """
    Loads workflow config files from a directory.
    Hot-reload: configs are re-read if the file's mtime has changed.
    """

    def __init__(self, config_dir: str):
        self.config_dir = config_dir
        self._cache: dict = {}       # workflow_id -> (WorkflowConfig, mtime)
        self._file_map: dict = {}    # workflow_id -> filepath
        self._load_all()

    def _load_all(self):
        if not os.path.isdir(self.config_dir):
            return
        for fname in os.listdir(self.config_dir):
            if fname.endswith(".json"):
                fpath = os.path.join(self.config_dir, fname)
                try:
                    self._load_file(fpath)
                except ConfigValidationError as e:
                    print(f"[ConfigLoader] Config validation error in {fname}: {e}")
                except Exception as e:
                    print(f"[ConfigLoader] Failed to load {fname}: {e}")

    def _load_file(self, fpath: str) -> "WorkflowConfig":
        with open(fpath) as f:
            raw = json.load(f)
        config = WorkflowConfig(raw)   # validates on construction
        mtime = os.path.getmtime(fpath)
        self._cache[config.workflow_id] = (config, mtime)
        self._file_map[config.workflow_id] = fpath
        return config

    def get(self, workflow_id: str) -> Optional[WorkflowConfig]:
        """Get config, auto-reloading if the file has changed (hot-reload)."""
        fpath = self._file_map.get(workflow_id)
        if fpath and os.path.exists(fpath):
            current_mtime = os.path.getmtime(fpath)
            cached = self._cache.get(workflow_id)
            if cached is None or current_mtime > cached[1]:
                print(f"[ConfigLoader] Hot-reloading: {workflow_id}")
                return self._load_file(fpath)
            return cached[0]
        return None

    def list_workflows(self) -> list:
        self._load_all()
        return [cfg.to_summary() for (cfg, _) in self._cache.values()]

    def reload(self, workflow_id: str) -> Optional[WorkflowConfig]:
        fpath = self._file_map.get(workflow_id)
        if fpath:
            return self._load_file(fpath)
        return None
