"""WP4 ingest: the build spec's ingest scenarios 1 to 8, proposals, manifests and the worker routes.

Each scenario runs against FakeLims, and also against the real igi-lims app when IGI_LIMS_DIR names
a checkout (with its requirements installed here).
"""
from __future__ import annotations

import base64
import hashlib
import json
import os
from datetime import datetime, timedelta, timezone

import pytest

from igi_automaton.worker import manifests
from igi_automaton.worker.app import create_app
from igi_automaton.worker.ingest import Ingest, file_kind, propose, stem
from igi_automaton.worker.lims import Lims
from igi_automaton.worker.settings import Settings
from igi_automaton.worker.storage import FakeStorage

from lims_backends import FakeLims, RealLims

INC, DATA, V, D = "test-incoming", "test-data", "vnd-a", "DLV-0001"
R1, R2 = b"@r1\nACGT\n+\nIIII\n" * 50, b"@r2\nTGCA\n+\nIIII\n" * 50
REPORT = b"%PDF-1.4 delivery report"


def md5(b: bytes) -> str:
    return hashlib.md5(b).hexdigest()


def md5sums(**files: bytes) -> bytes:
    return "".join(f"{md5(data)}  {name}\n" for name, data in files.items()).encode()


BACKENDS = ["fake"] + (["real"] if os.environ.get("IGI_LIMS_DIR") else [])


@pytest.fixture(params=BACKENDS)
def lims(request):
    b = FakeLims() if request.param == "fake" else RealLims(os.environ["IGI_LIMS_DIR"])
    yield b
    b.close()


class Clock:
    def __init__(self):
        self.now = datetime.now(timezone.utc)

    def __call__(self):
        return self.now

    def advance(self, hours):
        self.now += timedelta(hours=hours)


@pytest.fixture
def world(lims):
    env = {"buckets": {"incoming": INC, "data": DATA}, "vendors": [{"code": "VND-A", "folder": V}],
           "overrides": {"timeouts": {"manifest_missing_hours": 1, "no_manifest_hours": 1}}}
    clock = Clock()
    lims.clock = clock
    storage = FakeStorage()
    ingest = Ingest(Settings.build(env), Lims(lims.send), storage, clock)

    class W:
        pass
    w = W()
    w.lims, w.storage, w.ingest, w.clock = lims, storage, ingest, clock

    def upload(rel, data, folder=D):
        name = f"{V}/{folder}/{rel}"
        storage.put(INC, name, data)
        return ingest.on_object(INC, name)
    w.upload = upload
    return w


def files_of(w, did="d-0001"):
    return {f["incoming_path"]: f for f in w.lims.delivery(did)["files"]}


# ---------------------------------------------------------------------- the eight scenarios

def test_1_manifest_uploaded_last(world):
    w = world
    w.upload("reads/S1_R1.fastq.gz", R1)
    w.upload("reads/S1_R2.fastq.gz", R2)
    out = w.upload("report.pdf", REPORT)
    assert out.state == "receiving" and not out.promoted
    assert {f["state"] for f in files_of(w).values()} == {"unlisted"}
    out = w.upload("md5sums.txt", md5sums(**{"reads/S1_R1.fastq.gz": R1, "reads/S1_R2.fastq.gz": R2,
                                             "report.pdf": REPORT}))
    assert out.state == "awaiting_association" and out.proposals == 1
    f = files_of(w)
    assert {x["state"] for x in f.values()} == {"promoted"} and len(f) == 4
    assert f[f"{D}/reads/S1_R1.fastq.gz"]["data_uri"] == f"gs://{DATA}/deliveries/d-0001/reads/S1_R1.fastq.gz"
    assert f[f"{D}/reads/S1_R1.fastq.gz"]["computed_md5"] == md5(R1) and f[f"{D}/report.pdf"]["is_reads"] is False
    assert f[f"{D}/md5sums.txt"]["state"] == "promoted"
    assert w.storage.names(INC) == []                                  # incoming emptied
    assert w.storage.data(DATA, "deliveries/d-0001/reads/S1_R2.fastq.gz") == R2


def test_2_manifest_uploaded_first(world):
    w = world
    w.upload("md5sums.txt", md5sums(**{"S1_R1.fastq.gz": R1, "S1_R2.fastq.gz": R2}))
    out = w.upload("S1_R1.fastq.gz", R1)
    assert out.state == "receiving" and out.promoted == [f"{D}/S1_R1.fastq.gz"]     # promoted as soon as verified
    assert files_of(w)[f"{D}/md5sums.txt"]["state"] == "landed"                     # the manifest waits
    out = w.upload("S1_R2.fastq.gz", R2)
    assert out.state == "awaiting_association"
    assert {x["state"] for x in files_of(w).values()} == {"promoted"}


def test_3_listed_file_never_arrives(world):
    w = world
    w.upload("md5sums.txt", md5sums(**{"S1_R1.fastq.gz": R1, "S1_R2.fastq.gz": R2}))
    w.upload("S1_R1.fastq.gz", R1)
    w.clock.advance(0.5)
    assert w.ingest.poll()[0].state == "receiving"
    w.clock.advance(1)
    out = w.ingest.poll()[0]
    assert out.state == "incomplete" and len(out.tasks) == 1
    again = w.ingest.poll()[0]
    assert again.tasks == out.tasks                                     # one task, however many ticks
    assert [t["kind"] for t in w.lims.open_tasks()] == ["delivery_incomplete"]
    out = w.upload("S1_R2.fastq.gz", R2)                                # it turns up after all
    assert out.state == "awaiting_association"


def test_4_corrupted_file_then_reupload(world):
    w = world
    w.upload("md5sums.txt", md5sums(**{"S1_R1.fastq.gz": R1, "S1_R2.fastq.gz": R2}))
    w.upload("S1_R1.fastq.gz", R1)
    out = w.upload("S1_R2.fastq.gz", R2[:-7] + b"XXXXXXX")
    assert out.state == "receiving" and len(out.tasks) == 1
    f = files_of(w)[f"{D}/S1_R2.fastq.gz"]
    assert f["state"] == "mismatch" and f["vendor_md5"] == md5(R2) and f["computed_md5"] != md5(R2)
    assert [t["kind"] for t in w.lims.open_tasks()] == ["file_mismatch"]
    assert w.storage.data(DATA, "deliveries/d-0001/S1_R2.fastq.gz") is None           # never promoted
    out = w.upload("S1_R2.fastq.gz", R2)                                               # the re-upload
    assert out.state == "awaiting_association"
    assert w.storage.data(DATA, "deliveries/d-0001/S1_R2.fastq.gz") == R2


def test_5_no_manifest_then_closed_unverified(world):
    w = world
    w.upload("S1_R1.fastq.gz", R1)
    w.upload("S1_R2.fastq.gz", R2)
    w.clock.advance(2)
    out = w.ingest.poll()[0]
    assert out.state == "receiving" and len(out.tasks) == 1
    assert [t["kind"] for t in w.lims.open_tasks()] == ["delivery_no_manifest"]
    w.lims.close_unverified("d-0001")                                   # a person closes it in the LIMS
    out = w.ingest.poll()[0]
    assert out.state == "awaiting_association" and len(out.promoted) == 2
    d = w.lims.delivery("d-0001")
    assert d["unverified"] is True
    f = files_of(w)[f"{D}/S1_R1.fastq.gz"]
    assert f["state"] == "promoted" and f["vendor_md5"] is None and f["computed_md5"] == md5(R1)   # hash recorded


def test_6_unlisted_file(world):
    w = world
    w.upload("S1_R1.fastq.gz", R1)
    w.upload("S1_R2.fastq.gz", R2)
    w.upload("notes.txt", b"extra file")
    out = w.upload("md5sums.txt", md5sums(**{"S1_R1.fastq.gz": R1, "S1_R2.fastq.gz": R2}))
    assert out.state == "receiving"
    f = files_of(w)
    assert f[f"{D}/notes.txt"]["state"] == "unlisted" and f[f"{D}/S1_R1.fastq.gz"]["state"] == "promoted"
    assert w.storage.data(INC, f"{V}/{D}/notes.txt") == b"extra file"                # not promoted
    assert [t["kind"] for t in w.lims.open_tasks()] == ["file_unlisted"]
    # the vendor sends a corrected manifest that lists it
    out = w.upload("md5sums.txt", md5sums(**{"S1_R1.fastq.gz": R1, "S1_R2.fastq.gz": R2, "notes.txt": b"extra file"}))
    assert out.state == "awaiting_association"
    assert files_of(w)[f"{D}/notes.txt"]["state"] == "promoted"


def test_7_file_replaced_during_promotion(world):
    w = world
    w.upload("md5sums.txt", md5sums(**{"S1_R1.fastq.gz": R1}))
    name = f"{V}/{D}/S1_R1.fastq.gz"
    first = w.storage.put(INC, name, R1)
    replaced = {}

    def vendor_reuploads(bucket, obj):
        if obj == name and not replaced:
            replaced["gen"] = w.storage.put(INC, name, R1)              # same bytes, a new generation
    w.storage.before_copy = vendor_reuploads
    out = w.ingest.on_object(INC, name)
    assert out.promoted == [] and out.state == "receiving"              # the old version is not promoted
    out = w.ingest.on_object(INC, name)
    assert out.state == "awaiting_association"
    f = files_of(w)[f"{D}/S1_R1.fastq.gz"]
    assert f["generation"] == replaced["gen"] != first                  # the new version, verified from the start
    assert ("md5", INC, name, replaced["gen"]) in w.storage.calls
    assert w.storage.count("delete") == 2                               # the new R1 and the manifest


def test_8_every_event_twice(world):
    w = world
    for rel, data in (("S1_R1.fastq.gz", R1), ("S1_R2.fastq.gz", R2),
                      ("md5sums.txt", md5sums(**{"S1_R1.fastq.gz": R1, "S1_R2.fastq.gz": R2}))):
        name = f"{V}/{D}/{rel}"
        w.storage.put(INC, name, data)
        w.ingest.on_object(INC, name)
        w.ingest.on_object(INC, name)
    w.ingest.poll()
    assert w.lims.delivery("d-0001")["state"] == "awaiting_association"
    assert w.storage.count("copy") == 3 and w.storage.count("delete") == 3
    md5_reads = [c for c in w.storage.calls if c[0] == "md5" and c[2].endswith(".fastq.gz")]
    assert len(md5_reads) == 2                                          # each read file hashed once
    assert len(files_of(w)) == 3 and w.lims.open_tasks() == []


def test_a_crash_after_copy_is_finished_on_the_next_pass(world):
    w = world
    w.upload("md5sums.txt", md5sums(**{"S1_R1.fastq.gz": R1}))
    name = f"{V}/{D}/S1_R1.fastq.gz"
    w.storage.put(INC, name, R1)
    lims_send = w.ingest.lims._send

    def fail_on_promoted(method, path, body, params):
        if method == "PUT" and path.endswith("/files") and body["files"][0]["state"] == "promoted":
            raise ConnectionError("LIMS unreachable")
        return lims_send(method, path, body, params)
    w.ingest.lims._send = fail_on_promoted
    with pytest.raises(ConnectionError):
        w.ingest.on_object(INC, name)
    w.ingest.lims._send = lims_send
    assert w.storage.data(DATA, "deliveries/d-0001/S1_R1.fastq.gz") == R1    # copied, LIMS not told
    out = w.ingest.poll()[0]
    assert out.state == "awaiting_association"
    assert w.storage.count("copy") == 3                                 # R1 twice (second finds the copy), manifest


# ---------------------------------------------------------------------- proposals

def test_proposals_match_submitted_libraries(world):
    w = world
    if w.lims.name == "real":
        tube = w.lims.tube()
    else:
        tube = "000042"
    gex, tcr = w.lims.submit([("SQ00001", tube, "ar-gex-tumor"), ("SQ00002", tube, "ar-tcr-tumor")])
    named = {"SQ00001_S1_L001_R1_001.fastq.gz": R1, "SQ00001_S1_L001_R2_001.fastq.gz": R2,     # by output ID
             f"{tube}/TCR_S2_L001_R1_001.fastq.gz": R1 + b"t", f"{tube}/TCR_S2_L001_R2_001.fastq.gz": R2 + b"t",
             "mystery_R1.fastq.gz": R1 + b"m", "mystery_R2.fastq.gz": R2 + b"m",
             "summary.html": b"<html></html>"}
    for rel, data in named.items():
        w.upload(rel, data)
    out = w.upload("md5sums.txt", md5sums(**named))
    assert out.state == "awaiting_association" and out.proposals == 3
    props = w.lims.proposals_of("d-0001")
    if w.lims.name == "fake":
        by_files = {tuple(sorted(p["files"])): p for p in props}
        assert by_files[(f"{D}/SQ00001_S1_L001_R1_001.fastq.gz", f"{D}/SQ00001_S1_L001_R2_001.fastq.gz")]["library_id"] == gex
        tcr_prop = by_files[(f"{D}/{tube}/TCR_S2_L001_R1_001.fastq.gz", f"{D}/{tube}/TCR_S2_L001_R2_001.fastq.gz")]
        assert tcr_prop["library_id"] == tcr and tcr_prop["evidence"] == "lims_number"
        new = by_files[(f"{D}/mystery_R1.fastq.gz", f"{D}/mystery_R2.fastq.gz")]
        assert "library_id" not in new and new["lims_number"] is None and new["evidence"] == "none"
    else:
        by_id = {p["library_id"]: p for p in props}
        assert by_id[gex]["state"] == "proposed" and len(by_id[gex]["files"]) == 2
        assert by_id[tcr]["state"] == "proposed" and by_id[tcr]["files"][0].startswith(f"{D}/{tube}/TCR")
        new = [p for p in props if p["library_id"] not in (gex, tcr)]
        assert len(new) == 1 and new[0]["lims_number"] is None and len(new[0]["files"]) == 2


def test_platforms_are_library_type_platforms():
    from igi_automaton import contracts
    from igi_automaton.worker.ingest import PLATFORM_OF_KIND
    known = {t["platform"] for t in contracts.library_types()}
    assert set().union(*PLATFORM_OF_KIND.values()) <= known
    types = {t["code"]: t for t in contracts.library_types()}
    libs = [{"library_id": 1, "state": "submitted", "delivery_id": None, "output_id": "SQ00001", "submitted_tube": "000066",
             "lims_number": "000090", "library_type": "ad-ont-wgs-tumor"},
            {"library_id": 2, "state": "submitted", "delivery_id": None, "output_id": "SQ00002", "submitted_tube": "000066",
             "lims_number": "000091", "library_type": "ad-hifi-wgs-tumor"}]
    [p] = propose([{"incoming_path": "D/000066/run1_pass.fastq.gz"}], libs, types)
    assert p["library_id"] == 1 and p["evidence"] == "lims_number"      # one FASTQ from that tube: the ONT library
    [p] = propose([{"incoming_path": "D/000066/m84001_hifi_reads.bam"}], libs, types)
    assert "library_id" not in p and p["lims_number"] == "000066"       # a BAM could be either: a person decides


def test_stem_and_kind():
    assert stem("a/SQ00001_S1_L001_R1_001.fastq.gz") == stem("a/SQ00001_S1_L001_R2_001.fastq.gz") == "a/SQ00001"
    assert stem("x_1.fq.gz") == stem("x_2.fq.gz") == "x"
    assert stem("run/tumor_hifi.bam") == "run/tumor_hifi"
    assert file_kind(["a_R1.fastq.gz", "a_R2.fastq.gz"]) == "paired_fastq"
    assert file_kind(["a.bam"]) == "bam" and file_kind(["a.fastq.gz"]) == "fastq"


def test_a_lims_number_that_names_no_submitted_tube_is_not_proposed():
    reads = [{"incoming_path": "D/261130_run/x_R1.fastq.gz"}, {"incoming_path": "D/261130_run/x_R2.fastq.gz"}]
    [p] = propose(reads, [], {})
    assert p["lims_number"] is None and p["evidence"] == "none"         # a date, not a tube


# ---------------------------------------------------------------------- manifests

def test_manifest_forms():
    entries, problems = manifests.parse("D/sub/md5sums.txt", f"{md5(R1)}  a.fq.gz\n{md5(R2)} *./b.fq.gz\n# note\n")
    assert entries == {"D/sub/a.fq.gz": md5(R1), "D/sub/b.fq.gz": md5(R2)} and not problems
    entries, _ = manifests.parse("D/x.bam.md5", md5(R1).upper() + "\n")
    assert entries == {"D/x.bam": md5(R1)}
    entries, _ = manifests.parse("D/x.bam.md5", f"{md5(R1)}  x.bam\n")
    assert entries == {"D/x.bam": md5(R1)}
    entries, _ = manifests.parse("D/checksums.txt", f"MD5 (r/a.fq.gz) = {md5(R1)}\n")
    assert entries == {"D/r/a.fq.gz": md5(R1)}
    entries, problems = manifests.parse("D/md5.txt", f"{md5(R1)}  ../../etc/passwd\nnot a line\n")
    assert entries == {} and len(problems) == 2
    assert manifests.is_manifest_name("D/MD5SUMS.txt") and manifests.is_manifest_name("D/a.fastq.gz.md5")
    assert not manifests.is_manifest_name("D/sample_R1.fastq.gz")


def test_a_file_named_like_a_manifest_that_is_not_one(world):
    w = world
    w.upload("checksums.txt", b"this vendor writes prose here")
    w.upload("S1_R1.fastq.gz", R1)
    f = files_of(w)
    assert f[f"{D}/checksums.txt"]["state"] == "unlisted" and f[f"{D}/S1_R1.fastq.gz"]["state"] == "unlisted"


def test_objects_outside_vendor_folders_are_ignored(world):
    w = world
    w.storage.put(INC, "unknown-vendor/D/x.fastq.gz", R1)
    assert w.ingest.on_object(INC, "unknown-vendor/D/x.fastq.gz") is None
    assert w.ingest.on_object(INC, f"{V}/loose-file.fastq.gz") is None
    assert w.ingest.on_object("another-bucket", f"{V}/{D}/x.fastq.gz") is None


# ---------------------------------------------------------------------- routes

def push(bucket, name, event="OBJECT_FINALIZE"):
    data = {"kind": "storage#object", "bucket": bucket, "name": name, "generation": "1", "metageneration": "1",
            "size": "10", "crc32c": "AAAAAA==", "timeCreated": "2026-12-08T15:00:00.000Z",
            "updated": "2026-12-08T15:00:00.000Z"}
    return {"message": {"data": base64.b64encode(json.dumps(data).encode()).decode(),
                        "attributes": {"eventType": event, "bucketId": bucket, "objectId": name, "objectGeneration": "1",
                                       "payloadFormat": "JSON_API_V1"},
                        "messageId": "1", "publishTime": "2026-12-08T15:00:01.000Z"},
            "subscription": "projects/example-project/subscriptions/igi-worker-storage"}


def test_routes(world):
    w = world
    from igi_automaton.worker.runs import Summary

    class NoRuns:
        def tick(self):
            return Summary()
    client = create_app(ingest=w.ingest, runs=NoRuns()).test_client()
    w.storage.put(INC, f"{V}/{D}/S1_R1.fastq.gz", R1)
    r = client.post("/events/storage", json=push(INC, f"{V}/{D}/S1_R1.fastq.gz"))
    assert r.status_code == 200 and r.get_json()["delivery"] == "d-0001"
    assert "S1_R1" not in r.get_data(as_text=True)                     # no file names in responses
    assert client.post("/events/storage", json=push(INC, f"{V}/{D}/S1_R1.fastq.gz", "OBJECT_DELETE")).status_code == 204
    assert client.post("/events/storage", json={"message": {}}).status_code == 400
    w.storage.put(INC, f"{V}/{D}/md5sums.txt", md5sums(**{"S1_R1.fastq.gz": R1}))
    r = client.post("/tick", json={"source": "scheduler"})
    assert r.get_json() == {"deliveries": 1, "promoted": 2, "tasks": 0, "runs_queued": 0, "runs_launched": 0,
                            "runs_progressed": 0, "runs_succeeded": 0, "runs_failed": 0, "run_problems": 0}
    assert client.post("/events/batch", json={}).status_code == 200      # a wake-up: runs are re-read
