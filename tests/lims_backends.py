"""LIMS backends for the worker's tests.

FakeLims keeps the few rules ingest relies on. RealLims runs the igi-lims app itself through its
test client when IGI_LIMS_DIR names a checkout (its requirements installed in this virtualenv), so
the same scenarios check the worker against the real API.
"""
from __future__ import annotations

import os
import sys
import tempfile

TOKEN = "worker-write"


class FakeLims:
    name = "fake"

    def __init__(self):
        self.deliveries: dict[str, dict] = {}
        self.files: dict[str, dict[str, dict]] = {}
        self.tasks: dict[str, dict] = {}
        self.libraries: list[dict] = []
        self.proposals: dict[str, list] = {}
        self.clock = None

    def _now(self):
        return self.clock().strftime("%Y-%m-%dT%H:%M:%SZ")

    def _dict(self, d):
        return dict(d)

    def send(self, method, path, body, params):
        p = path[len("/api"):]
        if method == "POST" and p == "/deliveries":
            for d in self.deliveries.values():
                if d["vendor"] == body["vendor"] and d["folder"] == body["folder"]:
                    return 200, self._dict(d)
            did = f"dlv-{len(self.deliveries) + 1:06d}"
            self.deliveries[did] = {"delivery_id": did, "vendor": body["vendor"], "folder": body["folder"],
                                    "state": "receiving", "unverified": False, "first_seen": self._now(),
                                    "last_upload_at": None, "completed_at": None}
            self.files[did] = {}
            return 201, self._dict(self.deliveries[did])
        if method == "GET" and p == "/deliveries":
            states = params["state"].split(",")
            return 200, {"deliveries": [self._dict(d) for d in self.deliveries.values() if d["state"] in states]}
        parts = p.strip("/").split("/")
        if parts[0] == "deliveries":
            did = parts[1]
            d = self.deliveries[did]
            if method == "GET":
                return 200, {**d, "files": [dict(f) for f in self.files[did].values()],
                             "libraries": [lib for lib in self.libraries if lib["delivery_id"] == did]}
            if method == "PATCH":
                if d["state"] == "associated":
                    return 409, {"error": "final"}
                if body["state"] == "awaiting_association" and not all(
                        f["state"] == "promoted" for f in self.files[did].values()):
                    return 409, {"error": "every file must be promoted"}
                d["state"] = body["state"]
                return 200, self._dict(d)
            if method == "PUT" and parts[2] == "files":
                for f in body["files"]:
                    old = self.files[did].get(f["incoming_path"])
                    if old and old["state"] == "promoted":
                        continue
                    if old and int(f["generation"]) < int(old["generation"]):
                        continue
                    if old is None or int(f["generation"]) > int(old["generation"]):
                        d["last_upload_at"] = self._now()
                    self.files[did][f["incoming_path"]] = {"ignored": False, "library_id": None, "data_uri": None,
                                                           "canonical_name": None, **f}
                return 200, {}
            if method == "PUT" and parts[2] == "proposals":
                self.proposals[did] = body["proposals"]
                for lib in self.libraries:
                    if lib["state"] == "proposed" and lib["delivery_id"] == did:
                        lib["state"], lib["delivery_id"] = "submitted", None
                for prop in body["proposals"]:
                    for lib in self.libraries:
                        if lib["library_id"] == prop.get("library_id"):
                            lib["state"], lib["delivery_id"] = "proposed", did
                return 200, {"libraries": []}
        if method == "GET" and p == "/libraries":
            states = params["state"].split(",")
            return 200, {"libraries": [dict(lib) for lib in self.libraries if lib["state"] in states]}
        if method == "POST" and p == "/tasks":
            t = self.tasks.get(body["dedupe_key"])
            if t:
                return 200, t
            t = {"task_id": f"tsk-{len(self.tasks) + 1:06d}", "state": "open", "owner": None, "snoozed_until": None, **body}
            self.tasks[body["dedupe_key"]] = t
            return 201, t
        raise AssertionError(f"FakeLims has no {method} {path}")

    # what people do in the LIMS
    def close_unverified(self, did):
        self.deliveries[did]["unverified"] = True

    def open_tasks(self):
        return [t for t in self.tasks.values() if t["state"] == "open"]

    def delivery(self, did):
        return self.send("GET", f"/api/deliveries/{did}", None, None)[1]

    def submit(self, libs):
        """[(output_id, lims_number, library_type)] -> library ids."""
        ids = []
        for oid, number, ltype in libs:
            lid = 100 + len(self.libraries)
            self.libraries.append({"library_id": lid, "state": "submitted", "delivery_id": None, "output_id": oid,
                                   "submitted_tube": number, "lims_number": f"9{number[1:]}", "library_type": ltype})
            ids.append(lid)
        return ids

    def proposals_of(self, did):
        return self.proposals.get(did, [])

    def close(self):
        pass


class RealLims:
    name = "real"

    def __init__(self, lims_dir: str):
        if lims_dir not in sys.path:
            sys.path.insert(0, lims_dir)
        os.environ["LIMS_API_WRITE_TOKEN"] = TOKEN
        from lims import create_app
        from lims.auth import create_user
        from lims.db import get_db, init_db
        fd, self.path = tempfile.mkstemp(suffix=".db")
        os.close(fd)
        self.app = create_app({"TESTING": True, "DATABASE": self.path, "DATABASE_URL": None, "SECRET_KEY": "test",
                               "WTF_CSRF_ENABLED": False})
        with self.app.app_context():
            init_db()
            conn = get_db()
            create_user(conn, "alice", "Alice A", "AA", "password1", "admin")
            conn.execute("INSERT INTO participant(participant_id, cohort_code, unc_number, site_code) "
                         "VALUES ('P101','MP','316','UNC')")
            conn.commit()
        self.worker = self.app.test_client()
        self.person = self.app.test_client()
        self.person.post("/login", data={"username": "alice", "password": "password1"})
        self.clock = None

    def send(self, method, path, body, params):
        r = self.worker.open(path, method=method, json=body, query_string=params, headers={"X-Api-Token": TOKEN})
        return r.status_code, r.get_json()

    def close_unverified(self, did):
        r = self.person.post(f"/deliveries/{did}/close", json={"reason": "vendor sent no checksums; confirmed by email"})
        assert r.status_code == 200, r.get_json()

    def open_tasks(self):
        return self.send("GET", "/api/tasks", None, {"state": "open"})[1]["tasks"]

    def delivery(self, did):
        return self.send("GET", f"/api/deliveries/{did}", None, None)[1]

    def tube(self) -> str:
        """A tumor cell-suspension tube for P101; returns its LIMS number."""
        fields = {"created_datetime": "2026-09-29T10:00", "sop_code": "NA", "biobank_source": "IH",
                  "status": "Available", "freezer": "NA", "rack": "NA", "box": "NA", "position": "A1", "notes": "NA"}
        r = self.person.post("/collections/new", data={
            "participant_id": "P101", "received_date": "2026-09-29", "specimen_code": "PF", "site_code": "UNC",
            "biobank_source": "IH", "received_from": "PIRL", "received_by": "AA", "container_type": "BAG",
            "transport_temp": "ambient", "appearance": "turbid", "quantity": "400", "unit": "mL", "notes": "NA"})
        cid = int(r.headers["Location"].split("/collections/")[1].split("/")[0])
        self.person.post(f"/collections/{cid}/tubes", data={"fraction": "PFM", "material": "CPU", "count": "1",
                                                           "quantity": "1", "unit": "mL", "created_by": "AA", **fields})
        from lims.db import get_db
        with self.app.app_context():
            serial = get_db().execute("SELECT max(serial) FROM sample").fetchone()[0]
        return f"{serial:06d}"

    def submit(self, libs):
        body = {"facility": "HTSF", "libraries": [{"lims_number": n, "library_type": t} for _, n, t in libs]}
        r = self.person.post("/submissions", json=body)
        assert r.status_code == 200, r.get_json()
        out = r.get_json()["libraries"]
        assert [lib["output_id"] for lib in out] == [oid for oid, _, _ in libs], "output IDs are issued in order"
        return [lib["library_id"] for lib in out]

    def proposals_of(self, did):
        return [{"library_id": lib["library_id"], "lims_number": lib["lims_number"], "state": lib["state"],
                 "files": sorted(f["incoming_path"] for f in self.delivery(did)["files"] if f["library_id"] == lib["library_id"])}
                for lib in self.delivery(did)["libraries"]]

    def close(self):
        for suffix in ("", "-wal", "-shm"):
            try:
                os.unlink(self.path + suffix)
            except FileNotFoundError:
                pass
