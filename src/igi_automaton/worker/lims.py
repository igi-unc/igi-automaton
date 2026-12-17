"""The LIMS automation API (contracts/openapi/lims-automation.yaml), as the worker calls it.

Every call carries the write token in X-Api-Token. On Cloud Run the worker also sends its own
identity token, which the LIMS's invoker check (and later Identity-Aware Proxy) requires.
"""
from __future__ import annotations

import os
import time
from typing import Any, Callable

Send = Callable[[str, str, Any, dict | None], tuple[int, Any]]


class LimsError(Exception):
    def __init__(self, status: int, body: Any, what: str):
        self.status, self.body = status, body
        problems = body.get("problems") if isinstance(body, dict) else None
        msg = body.get("error") if isinstance(body, dict) else str(body)[:200]
        super().__init__(f"{what}: HTTP {status}: {msg}" + (f" {problems}" if problems else ""))


class Conflict(LimsError):
    pass


def _metadata_identity_token(audience: str) -> str:
    import requests
    r = requests.get("http://metadata.google.internal/computeMetadata/v1/instance/service-accounts/default/identity",
                     params={"audience": audience, "format": "full"}, headers={"Metadata-Flavor": "Google"}, timeout=10)
    r.raise_for_status()
    return r.text


def http_send(base_url: str, token: str, identity: bool | None = None) -> Send:
    """A sender over HTTPS. identity=None: send an identity token when running on Cloud Run."""
    import requests
    session = requests.Session()
    use_identity = bool(os.environ.get("K_SERVICE")) if identity is None else identity
    cache: dict[str, Any] = {"token": None, "at": 0.0}

    def send(method, path, body, params):
        headers = {"X-Api-Token": token}
        if use_identity:
            if cache["token"] is None or time.time() - cache["at"] > 1800:
                cache["token"], cache["at"] = _metadata_identity_token(base_url), time.time()
            headers["Authorization"] = f"Bearer {cache['token']}"
        r = session.request(method, base_url + path, json=body, params=params, headers=headers, timeout=60,
                            allow_redirects=False)
        try:
            data = r.json()
        except ValueError:
            data = {"error": r.text[:200]}
        return r.status_code, data
    return send


class Lims:
    def __init__(self, send: Send):
        self._send = send

    def _call(self, method: str, path: str, body: Any = None, params: dict | None = None, what: str = "") -> Any:
        status, data = self._send(method, "/api" + path, body, params)
        if status == 409:
            raise Conflict(status, data, what or f"{method} {path}")
        if status >= 300:
            raise LimsError(status, data, what or f"{method} {path}")
        return data

    # deliveries
    def delivery(self, vendor: str, folder: str) -> dict:
        return self._call("POST", "/deliveries", {"vendor": vendor, "folder": folder}, what="create delivery")

    def delivery_detail(self, delivery_id: str) -> dict:
        return self._call("GET", f"/deliveries/{delivery_id}")

    def deliveries(self, states: list[str]) -> list[dict]:
        return self._call("GET", "/deliveries", params={"state": ",".join(states)})["deliveries"]

    def put_files(self, delivery_id: str, files: list[dict]) -> dict:
        return self._call("PUT", f"/deliveries/{delivery_id}/files", {"files": files}, what="record delivery files")

    def set_delivery_state(self, delivery_id: str, state: str) -> dict:
        return self._call("PATCH", f"/deliveries/{delivery_id}", {"state": state}, what=f"delivery state {state}")

    def put_proposals(self, delivery_id: str, proposals: list[dict]) -> list[dict]:
        return self._call("PUT", f"/deliveries/{delivery_id}/proposals", {"proposals": proposals},
                          what="propose libraries")["libraries"]

    # libraries and tasks
    def libraries(self, states: list[str]) -> list[dict]:
        return self._call("GET", "/libraries", params={"state": ",".join(states)})["libraries"]

    def open_task(self, kind: str, subject: dict, dedupe_key: str, roles: list[str]) -> dict:
        return self._call("POST", "/tasks", {"kind": kind, "subject": subject, "dedupe_key": dedupe_key,
                                             "assignee_roles": roles}, what=f"open task {kind}")

    def set_library_state(self, library_id: int, state: str, run_id: str | None = None,
                          reason_code: str | None = None) -> dict:
        body = {"state": state}
        if run_id:
            body["run_id"] = run_id
        if reason_code:
            body["reason_code"] = reason_code
        return self._call("PATCH", f"/libraries/{library_id}", body, what=f"library state {state}")

    def plans(self) -> list[dict]:
        """Per participant, analysis group and rule workflow: whether its inputs are ready (GET /api/automation/plans)."""
        return self._call("GET", "/automation/plans")["plans"]

    def participant_libraries(self, participant: str) -> dict:
        return self._call("GET", f"/participants/{participant}/libraries")

    # runs
    def runs(self, states: list[str] | None = None, workflow: str | None = None, participant: str | None = None) -> list[dict]:
        params = {k: v for k, v in (("state", ",".join(states or [])), ("workflow", workflow),
                                    ("participant", participant)) if v}
        return self._call("GET", "/runs", params=params)["runs"]

    def create_run(self, body: dict) -> dict:
        return self._call("POST", "/runs", body, what=f"create {body.get('workflow')} run")

    def update_run(self, run_id: str, body: dict) -> dict:
        return self._call("PATCH", f"/runs/{run_id}", body, what=f"update run {run_id}")

    def put_summary(self, run_id: str, body: dict) -> dict:
        return self._call("PUT", f"/runs/{run_id}/summary", body, what=f"summary of run {run_id}")

    def automation_state(self) -> dict:
        return self._call("GET", "/automation/state")

    # QC results (the existing seq-QC endpoint, per tube)
    def post_qc(self, lims_number: str, body: dict) -> dict:
        return self._call("POST", f"/samples/{lims_number}/qc", body, what="post QC results")
