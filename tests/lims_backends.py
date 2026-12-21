"""LIMS backends for the worker's tests.

FakeLims keeps the few rules ingest relies on. RealLims runs the igi-lims app itself through its
test client when IGI_LIMS_DIR names a checkout (its requirements installed in this virtualenv), so
the same scenarios check the worker against the real API.
"""
from __future__ import annotations

import os
from datetime import timedelta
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
        out = dict(d)
        out["copying"] = sum(1 for f in self.files[d["delivery_id"]].values() if _to_copy(f)) \
            if d["state"] == "associated" else 0
        return out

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
                return 200, {**self._dict(d), "files": [dict(f) for f in self.files[did].values()],
                             "libraries": [lib for lib in self.libraries if lib["delivery_id"] == did]}
            if method == "PATCH":
                if d["state"] == "associated":
                    return 409, {"error": "final"}
                if body["state"] == "awaiting_association" and not all(
                        _ready(f, d["unverified"]) for f in self.files[did].values()):
                    return 409, {"error": "every file must be verified"}
                d["state"] = body["state"]
                return 200, self._dict(d)
            if method == "PUT" and parts[2] == "files":
                if d["state"] == "associated":           # the worker's copies, under the names confirmation gave
                    for f in body["files"]:
                        old = self.files[did].get(f["incoming_path"])
                        if old is None or old["data_name"] is None or f["state"] != "promoted" or \
                                not f["data_uri"].endswith(f"/deliveries/{did}/{old['data_name']}"):
                            return 409, {"error": "only copies under confirmed names"}
                    for f in body["files"]:
                        self.files[did][f["incoming_path"]].update(state="promoted", data_uri=f["data_uri"],
                                                                   computed_md5=f["computed_md5"])
                    return 200, {}
                for f in body["files"]:
                    old = self.files[did].get(f["incoming_path"])
                    if old and old["state"] == "promoted":
                        continue
                    if old and int(f["generation"]) < int(old["generation"]):
                        continue
                    if old is None or int(f["generation"]) > int(old["generation"]):
                        d["last_upload_at"] = self._now()
                    self.files[did][f["incoming_path"]] = {"ignored": False, "library_id": None, "data_uri": None,
                                                           "canonical_name": None, "data_name": None,
                                                           "discarded_at": None, "discard_after": None, **f}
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

    def confirm(self, did, ignored=()):
        """Every proposal confirmed as it stands; returns {incoming_path: data_name}. Reads take a stand-in v2.3 name."""
        d = self.deliveries[did]
        assert d["state"] == "awaiting_association"
        for n, (path, f) in enumerate(sorted(self.files[did].items())):
            rel = path.split("/", 1)[1]
            if path in ignored:
                f.update(ignored=True, data_name=None)
            else:
                f["data_name"] = f"LIB-1_T-RNA-ILM_SQ{n + 1:05d}_{rel.rsplit('/', 1)[-1]}" if f["is_reads"] else rel
        d["state"] = "associated"
        return {p: f["data_name"] for p, f in self.files[did].items()}

    def discard(self, did, paths):
        for p in paths:
            assert self.files[did][p]["ignored"]
            self.files[did][p]["discarded_at"] = self._now()
            self.files[did][p]["discard_after"] = (self.clock() + timedelta(days=7)).strftime("%Y-%m-%dT%H:%M:%SZ")
        if not any(f["ignored"] and not f["discarded_at"] for f in self.files[did].values()):
            for t in self.tasks.values():
                if t["kind"] == "files_not_kept" and t["subject"]["id"] == did:
                    t["state"] = "closed"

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


def _ready(f, unverified):
    return f["state"] in ("verified", "promoted") or (unverified and f["state"] == "unlisted"
                                                      and f.get("computed_md5") is not None)


def _to_copy(f):
    return f.get("data_name") is not None and (f["state"] != "promoted"
                                               or not (f.get("data_uri") or "").endswith("/" + f["data_name"]))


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

    def confirm(self, did, ignored=()):
        """A person confirms every proposal as it stands (a new library on a fresh tube; reasons given for any doubt).
        Returns {incoming_path: data_name}."""
        detail = self.delivery(did)
        libs = []
        for lib in detail["libraries"]:
            fl = [f["incoming_path"] for f in detail["files"]
                  if f["library_id"] == lib["library_id"] and f["incoming_path"] not in ignored]
            if not fl:
                continue
            entry = {"library_id": lib["library_id"], "files": fl, "reason": "test"}
            if not lib.get("submitted_at") and not lib.get("topup_of"):
                entry.update(lims_number=self.tube(), library_type="ar-rna-tumor")
            libs.append(entry)
        r = self.person.post(f"/deliveries/{did}/confirm", json={"libraries": libs, "ignored": list(ignored)})
        assert r.status_code == 200, r.get_json()
        return {f["incoming_path"]: f["data_name"] for f in self.delivery(did)["files"]}

    def discard(self, did, paths):
        r = self.person.post(f"/deliveries/{did}/discard", json={"paths": list(paths), "reason": "not ours"})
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
