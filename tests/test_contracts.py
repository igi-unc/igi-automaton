"""WP0 acceptance: every schema is valid and validates its examples; the contracts agree with
each other and with the build spec."""
from __future__ import annotations

import base64
import json
import re
from pathlib import Path

import jsonschema
import pytest
import yaml
from jsonschema import Draft202012Validator, FormatChecker

from igi_automaton import contracts as C

EX = C.CONTRACTS / "examples"
OPENAPI = C.CONTRACTS / "openapi" / "lims-automation.yaml"

EXAMPLE_SCHEMA = {
    "run_spec": "run_spec", "run_status": "run_status", "run_outputs": "run_outputs",
    "run_versions": "run_versions", "run_live": "run_live",
}
EVENT_SCHEMA = {
    "storage_": "events:storage_event", "gcs_object_": "events:gcs_object",
    "batch_": "events:batch_event", "tick": "events:tick",
}


def _examples():
    for folder, schema in EXAMPLE_SCHEMA.items():
        for p in sorted((EX / folder).glob("*.json")):
            yield pytest.param(schema, p, id=f"{folder}/{p.name}")
    for p in sorted((EX / "events").glob("*.json")):
        schema = next(s for prefix, s in EVENT_SCHEMA.items() if p.name.startswith(prefix))
        yield pytest.param(schema, p, id=f"events/{p.name}")


# ---------------------------------------------------------------- schemas and examples

@pytest.mark.parametrize("sid", C.schema_ids())
def test_schema_is_valid_draft_2020_12(sid):
    Draft202012Validator.check_schema(C._schemas()[sid])


@pytest.mark.parametrize("schema,path", list(_examples()))
def test_example_validates(schema, path):
    C.validate(schema, json.loads(path.read_text()))


@pytest.mark.parametrize("path", sorted((EX / "invalid").glob("*.json")), ids=lambda p: p.name)
def test_invalid_example_is_rejected(path):
    schema = path.name.split("__")[0]
    with pytest.raises(jsonschema.ValidationError):
        C.validate(schema, json.loads(path.read_text()))


def test_every_example_folder_is_checked():
    known = set(EXAMPLE_SCHEMA) | {"events", "invalid", "config"}
    assert {p.name for p in EX.iterdir() if p.is_dir()} <= known


def test_storage_event_data_is_an_object_resource():
    env = json.loads((EX / "events" / "storage_finalize.json").read_text())
    obj = json.loads(base64.b64decode(env["message"]["data"]))
    C.validate("events:gcs_object", obj)
    attrs = env["message"]["attributes"]
    assert attrs["objectId"] == obj["name"] and attrs["objectGeneration"] == obj["generation"]


def test_composite_upload_example_has_no_md5():
    # The worker must compute MD5 by reading the object: composite uploads carry none.
    obj = json.loads((EX / "events" / "gcs_object_composite.json").read_text())
    assert "md5Hash" not in obj and obj["componentCount"] > 1


def test_run_spec_example_paths_follow_the_storage_layout():
    spec = json.loads((EX / "run_spec" / "lens_p105.json").read_text())
    assert spec["results_uri"].endswith(f"/{spec['participant']}/{spec['workflow']}/{spec['run_id']}/")
    assert spec["workflows_uri"].endswith(f"/raft/{spec['workflow']}/{spec['participant']}/")
    for lib in spec["libraries"]:
        for f in lib["files"]:
            assert re.match(r"gs://[^/]+/deliveries/dlv-\d{6,}/", f["uri"])


# ---------------------------------------------------------------- idempotency key

def test_idempotency_key_vector():
    # Fixed test vector: any implementation (LIMS, worker) must reproduce it.
    assert C.idempotency_key("lens", "2.0.0-dev", [414, 412, 413], {}) == \
        "962068d27f32cfdf068865748c256fd0a16049c24ae8da5f3983c2846356383b"


def test_idempotency_key_properties():
    k = C.idempotency_key("lens", "2.0.0-dev", [1, 2, 3])
    assert k == C.idempotency_key("lens", "2.0.0-dev", [3, 2, 1], {})
    assert k != C.idempotency_key("lens", "2.0.0-dev", [1, 2, 3, 4])
    assert k != C.idempotency_key("lens", "2.0.1-dev", [1, 2, 3])
    assert k != C.idempotency_key("lens", "2.0.0-dev", [1, 2, 3], {"a": 1})
    with pytest.raises(ValueError):
        C.idempotency_key("lens", "2.0.0-dev", [1, 1])


def test_run_spec_example_key_matches_its_inputs():
    spec = json.loads((EX / "run_spec" / "lens_p105.json").read_text())
    ids = [lib["library_id"] for lib in spec["libraries"]]
    assert spec["idempotency_key"] == C.idempotency_key(spec["workflow"], spec["version"], ids, spec["params"])


# ---------------------------------------------------------------- library types

SPEC_LIBRARY_TYPES = [  # build spec, Library types, in order
    "ad-wes-tumor", "nd-wes-normal", "ad-wgs-tumor", "nd-wgs-normal", "ar-rna-tumor", "ar-gex-tumor",
    "ar-tcr-tumor", "ad-ont-wgs-tumor", "nd-ont-wgs-normal", "ar-ont-bulk-rna", "ar-ont-sc-rna",
    "ad-hifi-wgs-tumor", "nd-hifi-wgs-normal", "ar-kinnex-bulk", "ar-kinnex-sc",
]


def test_library_types_match_spec_and_every_enum():
    codes = [t["code"] for t in C.library_types()]
    assert codes == SPEC_LIBRARY_TYPES
    assert C._schemas()[C.URN + "common"]["$defs"]["library_type"]["enum"] == codes
    assert _openapi()["components"]["schemas"]["LibraryType"]["enum"] == codes


def test_library_type_tags_are_v2_3_and_one_to_one():
    types = C.library_types()
    tags = [t["tag"] for t in types]
    assert len(set(tags)) == len(tags)
    for t in types:
        assert t["tag"] == f"{t['role']}-{t['assay']}-{t['platform']}"
        assert t["code"].startswith(t["raft_prefix"] + "-")
        assert t["role"] == ("N" if t["raft_prefix"] in ("nd", "nr") else "T")
        assert t["analyte"] == ("RNA" if t["raft_prefix"] in ("ar", "nr") else "DNA")


def test_lens_minimum_set_matches_the_lens_rule():
    by_slot: dict[str, set] = {}
    for t in C.library_types():
        if t["lens_minimum_set"]:
            by_slot.setdefault(t["lens_minimum_set"], set()).add(t["code"])
            assert t["platform"] == "ILM" and not t["single_cell"]
    lens = C.workflows_config()["workflows"]["lens"]
    assert sorted(map(frozenset, by_slot.values()), key=sorted) == \
        sorted((frozenset(r["any_of"]) for r in lens["requires"]), key=sorted)


# ---------------------------------------------------------------- configuration

def test_workflows_config_defaults_match_open_decisions():
    cfg = C.workflows_config()
    assert cfg["gate"]["qc_pass_statuses"] == ["pass"]            # 3
    lens = cfg["workflows"]["lens"]
    assert lens["matched_dna_assay"] is True                       # 1
    assert lens["include"] == "one_library_per_type"               # 7
    assert lens["quiet_minutes"] == 20 and lens["auto"] is True
    assert cfg["limits"] == {"max_concurrent_runs": 5, "workflows_bucket_retention_days": 90}  # 2
    assert cfg["workflows"]["qc"]["trigger"] == "on_confirmation"


def test_environment_example_validates_and_overrides_known_workflows():
    env = C.load_yaml(C.REPO_ROOT / "config" / "environment.example.yaml")
    C.validate("config:environment", env)
    known = C.workflows_config()["workflows"]
    assert set(env["overrides"]["workflows"]) <= set(known)
    timeouts_schema = C._schemas()[C.URN + "config:workflows"]["$defs"]["timeouts"]["properties"]
    assert set(env["overrides"]["timeouts"]) <= set(timeouts_schema)


@pytest.mark.parametrize("change", [
    {"kind": "production"},                                            # no data_retention_days
    {"kind": "production", "data_retention_days": 3650, "iam_mode": "shared_editor"},
    {"iam_mode": "shared_editor", "slack": {"enabled": True, "channel_id": "C0EXAMPLE", "bot_token_secret": "slack-bot-token"}},
])
def test_production_environment_rules(change):
    env = C.load_yaml(C.REPO_ROOT / "config" / "environment.example.yaml")
    env.update(change)
    with pytest.raises(jsonschema.ValidationError):
        C.validate("config:environment", env)


def test_production_environment_with_retention_and_least_privilege_is_valid():
    env = C.load_yaml(C.REPO_ROOT / "config" / "environment.example.yaml")
    env.update({"kind": "production", "data_retention_days": 3650, "iam_mode": "least_privilege"})
    C.validate("config:environment", env)


def test_environment_requires_slack_details_when_enabled():
    env = C.load_yaml(C.REPO_ROOT / "config" / "environment.example.yaml")
    env["slack"] = {"enabled": True}
    with pytest.raises(jsonschema.ValidationError):
        C.validate("config:environment", env)


def test_pvacview_needs_the_lims_front_proxy():
    """pVACview is opened through the LIMS's front proxy (services/lims-front), so one image needs the other."""
    env = C.load_yaml(C.REPO_ROOT / "config" / "environment.example.yaml")
    digest = "@sha256:" + "0" * 64
    env["images"] = {"pvacview": "us-east1-docker.pkg.dev/example-project/igi/pvacview" + digest}
    with pytest.raises(jsonschema.ValidationError):
        C.validate("config:environment", env)
    env["images"]["lims_front"] = "us-east1-docker.pkg.dev/example-project/igi/lims-front" + digest
    C.validate("config:environment", env)


# ---------------------------------------------------------------- OpenAPI

def _openapi() -> dict:
    return yaml.safe_load(OPENAPI.read_text())


def test_openapi_document_is_valid():
    from openapi_spec_validator import validate
    validate(_openapi())


def _schema_validator(doc, schema):
    root = dict(schema)
    root["components"] = doc["components"]  # so '#/components/...' resolves
    return Draft202012Validator(root, format_checker=FormatChecker())


def _openapi_examples(doc):
    for path, item in doc["paths"].items():
        for method, op in item.items():
            if method == "parameters":
                continue
            body = op.get("requestBody", {}).get("content", {}).get("application/json", {})
            if "example" in body:
                yield f"{method.upper()} {path} request", body["schema"], body["example"]
            for code, resp in op.get("responses", {}).items():
                media = resp.get("content", {}).get("application/json", {}) if "content" in resp else {}
                if "example" in media:
                    yield f"{method.upper()} {path} {code}", media["schema"], media["example"]


def test_openapi_examples_validate():
    doc = _openapi()
    examples = list(_openapi_examples(doc))
    assert len(examples) >= 10
    for name, schema, example in examples:
        errors = list(_schema_validator(doc, schema).iter_errors(example))
        assert not errors, f"{name}: {errors[0].message}"


SHARED = {  # OpenAPI component -> common.schema.json $def
    "ParticipantId": "participant_id", "LimsNumber": "lims_number", "OutputId": "output_id",
    "AssayTag": "assay_tag", "LibraryId": "library_id", "DeliveryId": "delivery_id", "RunId": "run_id",
    "TaskId": "task_id", "BypassId": "bypass_id", "NotificationId": "notification_id",
    "VendorCode": "vendor_code", "WorkflowName": "workflow_name", "WorkflowVersion": "workflow_version",
    "RunnerName": "runner_name", "GcsUri": "gcs_uri", "GcsPrefix": "gcs_prefix", "Md5Hex": "md5_hex",
    "Sha256Hex": "sha256_hex", "Gate": "gate",
}


@pytest.mark.parametrize("component,defn", SHARED.items())
def test_openapi_identifiers_match_common_schema(component, defn):
    a = _openapi()["components"]["schemas"][component]
    b = C._schemas()[C.URN + "common"]["$defs"][defn]
    for key in ("type", "pattern", "enum", "minimum"):
        assert a.get(key) == b.get(key), f"{component}.{key}"


def test_states_match_the_build_spec():
    s = _openapi()["components"]["schemas"]
    assert s["DeliveryFileState"]["enum"] == ["landed", "verified", "mismatch", "unlisted", "promoted"]
    assert s["DeliveryState"]["enum"] == ["receiving", "incomplete", "awaiting_association", "associated"]
    assert s["LibraryState"]["enum"] == ["submitted", "proposed", "confirmed", "qc_running", "eligible", "blocked", "withdrawn"]
    assert s["RunState"]["enum"] == ["queued", "running", "succeeded", "failed", "cancelled"]


def test_spec_endpoints_are_all_present():
    paths = _openapi()["paths"]
    required = {
        ("/api/deliveries", "post"), ("/api/deliveries/{delivery_id}/files", "put"),
        ("/api/deliveries/{delivery_id}/proposals", "put"),
        ("/api/participants/{participant}/libraries", "get"), ("/api/libraries/{library_id}", "patch"),
        ("/api/runs", "post"), ("/api/runs/{run_id}", "patch"), ("/api/runs", "get"),
        ("/api/tasks", "post"), ("/api/tasks/{task_id}", "patch"), ("/api/automation/state", "get"),
    }
    present = {(p, m) for p, item in paths.items() for m in item if m != "parameters"}
    assert required <= present


def test_token_cannot_perform_session_only_actions():
    doc = _openapi()
    assert set(doc["x-session-only-actions"]) == {
        "confirm_delivery", "close_unverified_delivery", "withdraw_library", "bypass_gate",
        "pause_or_resume_automation", "launch_retry_or_cancel_run"}
    s = doc["components"]["schemas"]
    assert "associated" not in s["DeliveryPatch"]["properties"]["state"]["enum"]
    assert "withdrawn" not in s["LibraryPatch"]["properties"]["state"]["enum"]
    assert "cancelled" in s["RunState"]["enum"]  # set by the worker only after cancel_requested
    assert not set(s["RunCreate"]["properties"]) & {"trigger", "attempt"}  # worker: auto, attempt 1 only
    for path, item in doc["paths"].items():
        assert not re.search(r"confirm|bypass|withdraw|pause|resume|retry|cancel|close", path), path
        for m, op in item.items():
            if m == "parameters":
                continue
            body = json.dumps(op.get("requestBody", {}))
            assert "Bypass'" not in body and "#/components/schemas/Bypass\"" not in body


def test_task_kinds_match_notification_choices():
    kinds = _openapi()["components"]["schemas"]["TaskKind"]["enum"]
    tpl = C.notification_templates()["templates"]
    assert list(tpl["task_opened"]["fields"]["kind"]["choices"]) == kinds
    assert list(tpl["task_reminder"]["fields"]["kind"]["choices"]) == kinds


# ---------------------------------------------------------------- notifications

SAMPLE_VALUES = {
    "delivery_id": "dlv-000042", "run_id": "wrk-000184", "task_id": "tsk-000017", "participant": "P105",
    "vendor_code": "VND-A", "lims_number": "000123", "workflow": "lens", "count": 3,
}
SAMPLE_ID_RE = re.compile(r"IGI-[A-Z]{2}-P\d{3}-UNC\d{3}")


def _fields(tpl):
    return {k: (next(iter(v["choices"])) if v["type"] == "choice" else SAMPLE_VALUES[v["type"]])
            for k, v in tpl["fields"].items()}


@pytest.mark.parametrize("name", sorted(C.notification_templates()["templates"]))
def test_template_placeholders_are_declared_fields(name):
    tpl = C.notification_templates()["templates"][name]
    fields = set(tpl["fields"])
    used = C.placeholders(tpl["text"]) | C.placeholders(tpl["link"]) | C.placeholders(tpl["thread"])
    assert used == fields, "every declared field is used, and nothing undeclared is"
    assert C.placeholders(tpl["text"]) <= fields


@pytest.mark.parametrize("name", sorted(C.notification_templates()["templates"]))
def test_rendered_message_is_phi_free_and_marked_automated(name):
    tpls = C.notification_templates()
    out = C.render(name, _fields(tpls["templates"][name]), "https://lims.example.org", ["U0EXAMPLE1"])
    text = out["text"]
    assert text.splitlines()[-1] == tpls["footer"]
    assert not SAMPLE_ID_RE.search(text)
    assert "gs://" not in text and ".fastq" not in text and not re.search(r"\d{4}-\d{2}-\d{2}", text)
    assert re.match(r"https://lims\.example\.org/(deliveries|runs|tasks|participants)/[A-Za-z0-9-]+$", out["link"])


def test_render_matches_the_spec_wording():
    out = C.render("delivery_ready", {"delivery_id": "dlv-000042", "vendor": "VND-A", "libraries": 14},
                   "https://lims.example.org")
    assert out["text"].splitlines()[0] == "Delivery dlv-000042 from VND-A is ready: 14 libraries to confirm."
    out = C.render("run_finished", {"workflow": "lens", "run_id": "wrk-000184", "participant": "P105",
                                    "state": "succeeded"}, "https://lims.example.org")
    assert out["text"].splitlines()[0] == "LENS run wrk-000184 for P105 succeeded."
    assert out["thread_key"] == "participant:P105:lens"


@pytest.mark.parametrize("bad", [
    {"delivery_id": "dlv-000042", "vendor": "VND-A", "libraries": 14, "note": "free text"},
    {"delivery_id": "dlv-000042", "vendor": "VND-A"},
    {"delivery_id": "IGI-MP-P101-UNC316-DP0000-PF-TUM-HMD-01", "vendor": "VND-A", "libraries": 1},
    {"delivery_id": "dlv-000042", "vendor": "a vendor's real name", "libraries": 1},
    {"delivery_id": "dlv-000042", "vendor": "VND-A", "libraries": "14 (see sample sheet)"},
])
def test_render_rejects_untyped_or_extra_values(bad):
    with pytest.raises(C.TemplateError):
        C.render("delivery_ready", bad, "https://lims.example.org")


def test_render_rejects_bad_mentions_and_choices():
    with pytest.raises(C.TemplateError):
        C.render("delivery_ready", {"delivery_id": "dlv-000042", "vendor": "VND-A", "libraries": 1},
                 "https://lims.example.org", ["@steven"])
    with pytest.raises(C.TemplateError):
        C.render("run_finished", {"workflow": "lens", "run_id": "wrk-000184", "participant": "P105",
                                  "state": "exploded"}, "https://lims.example.org")
