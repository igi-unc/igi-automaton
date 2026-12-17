"""The worker's HTTP surface (Cloud Run): /events/storage, /events/batch and /tick.

Cloud Run's invoker check admits only the invoker account (Pub/Sub push and the scheduler), so
these routes carry no auth of their own. Responses and logs carry counts, never file names: object
names may contain sample IDs.
"""
from __future__ import annotations

import base64
import binascii
import json
import logging

from flask import Flask, jsonify, request

from .. import contracts
from .ingest import Ingest
from .runs import Runs
from .lims import Lims, LimsError, http_send
from .settings import Settings
from .storage import GcsStorage

log = logging.getLogger("igi.worker")


def create_app(settings: Settings | None = None, ingest: Ingest | None = None, runs: Runs | None = None) -> Flask:
    if not logging.getLogger("igi").handlers:      # gunicorn leaves the root logger at WARNING: keep the INFO lines
        h = logging.StreamHandler()
        h.setFormatter(logging.Formatter("%(levelname)s %(name)s %(message)s"))
        logging.getLogger("igi").addHandler(h)
        logging.getLogger("igi").setLevel(logging.INFO)
    app = Flask(__name__)
    state: dict = {}

    def get_ingest() -> Ingest:
        if ingest is not None:
            return ingest
        if "ingest" not in state:
            from .batch import Batch
            from .checksums import Checksums
            s = settings or Settings.from_env()
            storage = GcsStorage()
            batch = Batch(s.environment["gcp"]["project_id"], s.environment["gcp"]["region"])
            state["ingest"] = Ingest(s, Lims(http_send(s.lims_url, s.lims_token)), storage,
                                     checksums=Checksums(s, storage, batch))
        return state["ingest"]

    def get_runs() -> Runs:
        if runs is not None:
            return runs
        if "runs" not in state:
            from ..gcs import Gcs
            from .batch import Batch
            s = settings or Settings.from_env()
            state["runs"] = Runs(s, Lims(http_send(s.lims_url, s.lims_token)), Gcs(),
                                 Batch(s.environment["gcp"]["project_id"], s.environment["gcp"]["region"]))
        return state["runs"]

    @app.post("/events/storage")
    def storage_event():
        body = request.get_json(silent=True)
        errors = list(contracts.validator("events:storage_event").iter_errors(body)) if body is not None else ["none"]
        if errors:
            log.warning("storage event rejected: %d problem(s)", len(errors))
            return jsonify({"error": "not a storage event"}), 400      # Pub/Sub dead-letters it
        attrs = body["message"]["attributes"]
        if attrs["eventType"] != "OBJECT_FINALIZE":
            return "", 204
        try:
            json.loads(base64.b64decode(body["message"]["data"]))
        except (binascii.Error, ValueError):
            return jsonify({"error": "data is not base64 JSON"}), 400
        out = get_ingest().on_object(attrs["bucketId"], attrs["objectId"])
        return jsonify({"delivery": out.delivery_id if out else None, "state": out.state if out else None,
                        "promoted": len(out.promoted) if out else 0}), 200

    @app.post("/events/batch")
    def batch_event():
        # A wake-up only: the state is read from the Batch API, never from the message (contracts/README.md).
        out = get_runs().tick()
        return jsonify({"progressed": out.progressed, "succeeded": out.succeeded, "failed": out.failed,
                        "summarized": out.summarized}), 200

    @app.post("/tick")
    def tick():
        # The tick always re-evaluates deliveries: timeouts and closed deliveries move without uploads.
        # Without storage events (shared_editor mode) it is also how uploads are found.
        summary = {"deliveries": 0, "promoted": 0, "tasks": 0, "hashing": 0}
        for out in get_ingest().poll():
            summary["deliveries"] += 1
            summary["promoted"] += len(out.promoted)
            summary["tasks"] += len(out.tasks)
            summary["hashing"] += out.hashing
        r = get_runs().tick()
        summary.update({"runs_queued": r.queued, "runs_launched": r.launched, "runs_progressed": r.progressed,
                        "runs_succeeded": r.succeeded, "runs_failed": r.failed, "run_problems": len(r.problems)})
        log.info("tick %s", json.dumps(summary))
        return jsonify(summary), 200

    @app.errorhandler(LimsError)
    def lims_error(e):
        log.error("LIMS call failed: HTTP %s", e.status)
        return jsonify({"error": "LIMS call failed", "status": e.status}), 502

    return app
