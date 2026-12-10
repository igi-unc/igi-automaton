"""The worker's settings: the environment file (never in the repository) and config/workflows.yaml.

In least_privilege mode the environment file is mounted (IGI_ENVIRONMENT_FILE); in shared_editor
mode it arrives inline (IGI_ENVIRONMENT_YAML). Overrides in the environment file shorten timeouts
for tests (build spec, Test data).
"""
from __future__ import annotations

import copy
import os
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

import yaml

from ..contracts import REPO_ROOT


def _merge(base: dict, extra: dict) -> dict:
    out = copy.deepcopy(base)
    for k, v in (extra or {}).items():
        out[k] = _merge(out.get(k) or {}, v) if isinstance(v, dict) and isinstance(out.get(k), dict) else v
    return out


@dataclass
class Settings:
    environment: dict
    workflows: dict
    lims_url: str = ""
    lims_token: str = ""
    poll_incoming: bool = False
    vendors: dict[str, str] = field(default_factory=dict)      # incoming folder -> vendor code

    @property
    def buckets(self) -> dict:
        return self.environment["buckets"]

    @property
    def timeouts(self) -> dict:
        return self.workflows["timeouts"]

    @classmethod
    def build(cls, environment: dict, workflows: dict | None = None, **kw: Any) -> "Settings":
        wf = workflows if workflows is not None else yaml.safe_load((REPO_ROOT / "config" / "workflows.yaml").read_text())
        wf = _merge(wf, environment.get("overrides") or {})
        vendors = {v["folder"]: v["code"] for v in environment.get("vendors") or []}
        return cls(environment=environment, workflows=wf, vendors=vendors, **kw)

    @classmethod
    def from_env(cls) -> "Settings":
        if os.environ.get("IGI_ENVIRONMENT_YAML"):
            env = yaml.safe_load(os.environ["IGI_ENVIRONMENT_YAML"])
        else:
            env = yaml.safe_load(Path(os.environ.get("IGI_ENVIRONMENT_FILE", "/config/environment.yaml")).read_text())
        return cls.build(env, lims_url=os.environ.get("IGI_LIMS_URL", "").rstrip("/"),
                         lims_token=os.environ.get("IGI_LIMS_API_TOKEN", ""),
                         poll_incoming=os.environ.get("IGI_POLL_INCOMING") == "1")
