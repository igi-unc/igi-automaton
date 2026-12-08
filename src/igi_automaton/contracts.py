"""Load and validate the WP0 contracts.

Single entry point for every package that reads a contract file, so a contract change is a change
in ``contracts/`` only. Contract changes go through WP0 (see contracts/README.md).
"""
from __future__ import annotations

import hashlib
import json
import re
import string
from functools import lru_cache
from pathlib import Path
from typing import Any, Mapping

import yaml
from jsonschema import Draft202012Validator, FormatChecker
from referencing import Registry, Resource

REPO_ROOT = Path(__file__).resolve().parents[2]
CONTRACTS = REPO_ROOT / "contracts"
SCHEMAS = CONTRACTS / "schemas"
URN = "urn:igi-automaton:contracts:"


@lru_cache(maxsize=1)
def _schemas() -> dict[str, dict]:
    out = {}
    for path in sorted(SCHEMAS.rglob("*.schema.json")):
        schema = json.loads(path.read_text())
        out[schema["$id"]] = schema
    return out


@lru_cache(maxsize=1)
def registry() -> Registry:
    return Registry().with_resources(
        (sid, Resource.from_contents(schema)) for sid, schema in _schemas().items()
    )


def schema_ids() -> list[str]:
    return sorted(_schemas())


def validator(name: str) -> Draft202012Validator:
    """Validator for a schema by short name, e.g. 'run_spec' or 'events:tick'."""
    sid = name if name.startswith("urn:") else URN + name
    return Draft202012Validator(_schemas()[sid], registry=registry(), format_checker=FormatChecker())


def validate(name: str, instance: Any) -> None:
    validator(name).validate(instance)


def load_yaml(path: Path | str) -> Any:
    return yaml.safe_load(Path(path).read_text())


def library_types() -> list[dict]:
    data = load_yaml(CONTRACTS / "library_types.yaml")
    validate("config:library_types", data)
    return data["library_types"]


def workflows_config(path: Path | str | None = None) -> dict:
    data = load_yaml(path or REPO_ROOT / "config" / "workflows.yaml")
    validate("config:workflows", data)
    return data


def notification_templates() -> dict:
    data = load_yaml(CONTRACTS / "notifications" / "templates.yaml")
    validate("notification_templates", data)
    return data


# ---------------------------------------------------------------- idempotency key

def idempotency_key(workflow: str, version: str, library_ids, params: Mapping | None = None) -> str:
    """Hash of workflow, version, sorted input library ids and parameters (build spec, launch
    condition 4). Canonical JSON: sorted keys, no whitespace, UTF-8. The attempt number is not
    part of the key: a retry from the LIMS is a new attempt of the same key."""
    ids = sorted(int(i) for i in library_ids)
    if len(set(ids)) != len(ids):
        raise ValueError("duplicate library id")
    payload = {"library_ids": ids, "params": dict(params or {}), "version": str(version),
               "workflow": str(workflow)}
    canonical = json.dumps(payload, sort_keys=True, separators=(",", ":"), ensure_ascii=False)
    return hashlib.sha256(canonical.encode("utf-8")).hexdigest()


# ---------------------------------------------------------------- notifications

_FIELD_DEF = {
    "delivery_id": "delivery_id", "run_id": "run_id", "task_id": "task_id",
    "participant": "participant_id", "vendor_code": "vendor_code", "lims_number": "lims_number",
    "workflow": "workflow_name",
}


class TemplateError(ValueError):
    pass


def _field_pattern(ftype: str) -> re.Pattern:
    common = _schemas()[URN + "common"]["$defs"]
    return re.compile(common[_FIELD_DEF[ftype]]["pattern"])


def check_field(ftype: str, spec: Mapping, value: Any) -> str:
    """Validate one typed field value and return the text to print."""
    if ftype == "count":
        if not isinstance(value, int) or isinstance(value, bool) or value < 0:
            raise TemplateError(f"count must be a non-negative integer, got {value!r}")
        return str(value)
    if ftype == "choice":
        if value not in spec["choices"]:
            raise TemplateError(f"{value!r} is not one of {sorted(spec['choices'])}")
        return spec["choices"][value]
    if not isinstance(value, str) or not _field_pattern(ftype).fullmatch(value):
        raise TemplateError(f"{value!r} is not a valid {ftype}")
    return value.upper() if ftype == "workflow" else value


def placeholders(text: str) -> set[str]:
    return {name for _, name, _, _ in string.Formatter().parse(text) if name}


def render(template_name: str, fields: Mapping[str, Any], lims_url: str,
           mentions: list[str] | None = None) -> dict:
    """Reference renderer: returns {'text', 'thread_key', 'link'}. Unknown or missing fields are an
    error, so nothing but declared, typed values can reach Slack."""
    tpls = notification_templates()
    tpl = tpls["templates"][template_name]
    declared = tpl["fields"]
    if set(fields) != set(declared):
        raise TemplateError(f"fields {sorted(fields)} != declared {sorted(declared)}")
    shown = {k: check_field(v["type"], v, fields[k]) for k, v in declared.items()}
    raw = {k: str(fields[k]) for k in declared}
    for sid in mentions or []:
        if not re.fullmatch(r"[UW][A-Z0-9]{6,}", sid):
            raise TemplateError(f"bad Slack user id {sid!r}")
    body = tpl["text"].format(**shown)
    if mentions:
        body = " ".join(f"<@{m}>" for m in mentions) + " " + body
    link = lims_url.rstrip("/") + tpl["link"].format(**raw)
    text = f"{body}\n<{link}|{tpls['link_text']}>\n{tpls['footer']}"
    return {"text": text, "thread_key": tpl["thread"].format(**raw), "link": link}
