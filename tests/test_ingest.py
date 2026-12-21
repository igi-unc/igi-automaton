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


def files_of(w, did="dlv-000001"):
    return {f["incoming_path"]: f for f in w.lims.delivery(did)["files"]}


# ---------------------------------------------------------------------- the eight scenarios

def held(w, rel):
    return (INC, f"{V}/{D}/{rel}") in w.storage.held


def confirm_and_copy(w, did="dlv-000001", ignored=()):
    """A person confirms the delivery in the LIMS; the worker's next tick copies the files."""
    names = w.lims.confirm(did, ignored=ignored)
    outs = [o for o in w.ingest.poll() if o.delivery_id == did]
    return names, (outs[0] if outs else None)


def test_1_manifest_uploaded_last(world):
    w = world
    w.upload("reads/S1_R1.fastq.gz", R1)
    w.upload("reads/S1_R2.fastq.gz", R2)
    out = w.upload("report.pdf", REPORT)
    assert out.state == "receiving" and not out.promoted
    assert {f["state"] for f in files_of(w).values()} == {"unlisted"}
    assert not held(w, "report.pdf")                                     # still the vendor's to change
    out = w.upload("md5sums.txt", md5sums(**{"reads/S1_R1.fastq.gz": R1, "reads/S1_R2.fastq.gz": R2,
                                             "report.pdf": REPORT}))
    assert out.state == "awaiting_association" and out.proposals == 1
    f = files_of(w)
    assert {x["state"] for x in f.values()} == {"verified"} and len(f) == 4
    assert f[f"{D}/reads/S1_R1.fastq.gz"]["computed_md5"] == md5(R1) and f[f"{D}/report.pdf"]["is_reads"] is False
    assert w.storage.names(DATA) == [] and w.storage.count("copy") == 0     # nothing copied before confirmation
    assert all(held(w, rel) for rel in ("reads/S1_R1.fastq.gz", "reads/S1_R2.fastq.gz", "report.pdf", "md5sums.txt"))
    with pytest.raises(FakeStorage.Held):
        w.storage.remove(INC, f"{V}/{D}/reads/S1_R1.fastq.gz")              # the vendor cannot delete it now

    names, out = confirm_and_copy(w)
    r1 = names[f"{D}/reads/S1_R1.fastq.gz"]
    assert "_SQ" in r1 and r1.endswith("S1_R1.fastq.gz") and "/" not in r1           # its v2.3 name, flat
    assert names[f"{D}/report.pdf"] == "report.pdf" and names[f"{D}/md5sums.txt"] == "md5sums.txt"
    assert len(out.promoted) == 4
    f = files_of(w)
    assert {x["state"] for x in f.values()} == {"promoted"}
    assert f[f"{D}/reads/S1_R1.fastq.gz"]["data_uri"] == f"gs://{DATA}/deliveries/dlv-000001/{r1}"
    assert w.storage.data(DATA, f"deliveries/dlv-000001/{r1}") == R1
    assert w.storage.data(DATA, "deliveries/dlv-000001/report.pdf") == REPORT
    assert w.storage.names(INC) == [] and not w.storage.held                       # incoming emptied
    assert w.ingest.poll() == []                                                    # nothing left to do


def test_2_manifest_uploaded_first(world):
    w = world
    w.upload("md5sums.txt", md5sums(**{"S1_R1.fastq.gz": R1, "S1_R2.fastq.gz": R2}))
    out = w.upload("S1_R1.fastq.gz", R1)
    assert out.state == "receiving" and out.promoted == []                         # verified, not copied
    assert files_of(w)[f"{D}/S1_R1.fastq.gz"]["state"] == "verified"
    out = w.upload("S1_R2.fastq.gz", R2)
    assert out.state == "awaiting_association"
    assert {x["state"] for x in files_of(w).values()} == {"verified"}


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
    out = w.upload("S1_R2.fastq.gz", R2)                                               # the re-upload
    assert out.state == "awaiting_association"
    names, _ = confirm_and_copy(w)
    assert w.storage.data(DATA, f"deliveries/dlv-000001/{names[f'{D}/S1_R2.fastq.gz']}") == R2


def test_5_no_manifest_then_closed_unverified(world):
    w = world
    w.upload("S1_R1.fastq.gz", R1)
    w.upload("S1_R2.fastq.gz", R2)
    w.clock.advance(2)
    out = w.ingest.poll()[0]
    assert out.state == "receiving" and len(out.tasks) == 1
    assert [t["kind"] for t in w.lims.open_tasks()] == ["delivery_no_manifest"]
    w.lims.close_unverified("dlv-000001")                                   # a person closes it in the LIMS
    out = w.ingest.poll()[0]
    assert out.state == "awaiting_association" and out.promoted == []
    d = w.lims.delivery("dlv-000001")
    assert d["unverified"] is True
    f = files_of(w)[f"{D}/S1_R1.fastq.gz"]
    assert f["state"] == "unlisted" and f["vendor_md5"] is None and f["computed_md5"] == md5(R1)   # hash recorded
    _, out = confirm_and_copy(w)
    assert len(out.promoted) == 2 and files_of(w)[f"{D}/S1_R1.fastq.gz"]["state"] == "promoted"


def test_6_unlisted_file(world):
    w = world
    w.upload("S1_R1.fastq.gz", R1)
    w.upload("S1_R2.fastq.gz", R2)
    w.upload("notes.txt", b"extra file")
    out = w.upload("md5sums.txt", md5sums(**{"S1_R1.fastq.gz": R1, "S1_R2.fastq.gz": R2}))
    assert out.state == "receiving"
    f = files_of(w)
    assert f[f"{D}/notes.txt"]["state"] == "unlisted" and f[f"{D}/S1_R1.fastq.gz"]["state"] == "verified"
    assert [t["kind"] for t in w.lims.open_tasks()] == ["file_unlisted"]
    # the vendor sends a corrected manifest that lists it
    out = w.upload("md5sums.txt", md5sums(**{"S1_R1.fastq.gz": R1, "S1_R2.fastq.gz": R2, "notes.txt": b"extra file"}))
    assert out.state == "awaiting_association"
    assert files_of(w)[f"{D}/notes.txt"]["state"] == "verified"


def test_7_a_replaced_file_is_verified_again_until_the_delivery_is_complete(world):
    w = world
    w.upload("md5sums.txt", md5sums(**{"S1_R1.fastq.gz": R1, "S1_R2.fastq.gz": R2}))
    name = f"{V}/{D}/S1_R1.fastq.gz"
    first = w.storage.put(INC, name, R1, composite=True)               # parts uploads: the worker reads them
    w.ingest.on_object(INC, name)
    again = w.storage.put(INC, name, R1, composite=True)               # same bytes, a new generation
    out = w.ingest.on_object(INC, name)
    f = files_of(w)[f"{D}/S1_R1.fastq.gz"]
    assert f["generation"] == again != first and f["state"] == "verified"
    assert ("md5", INC, name, again) in w.storage.calls
    out = w.upload("S1_R2.fastq.gz", R2)
    assert out.state == "awaiting_association"
    with pytest.raises(FakeStorage.Held):                               # complete: frozen until confirmed
        w.storage.put(INC, name, b"something else")
    # the vendor adds a file nobody listed: the delivery is open again, and so are its files
    out = w.upload("late.txt", b"late")
    assert out.state == "receiving" and not w.storage.held
    w.storage.remove(INC, f"{V}/{D}/late.txt")
    w.ingest.poll()
    assert w.lims.delivery("dlv-000001")["state"] == "receiving"        # the LIMS remembers late.txt (unlisted)


def test_8_every_event_twice(world):
    w = world
    for rel, data in (("S1_R1.fastq.gz", R1), ("S1_R2.fastq.gz", R2),
                      ("md5sums.txt", md5sums(**{"S1_R1.fastq.gz": R1, "S1_R2.fastq.gz": R2}))):
        name = f"{V}/{D}/{rel}"
        w.storage.put(INC, name, data, composite=True)
        w.ingest.on_object(INC, name)
        w.ingest.on_object(INC, name)
    w.ingest.poll()
    assert w.lims.delivery("dlv-000001")["state"] == "awaiting_association"
    assert w.storage.count("copy") == 0 and w.storage.count("hold") == 3
    md5_reads = [c for c in w.storage.calls if c[0] == "md5" and c[2].endswith(".fastq.gz")]
    assert len(md5_reads) == 2                                          # each read file hashed once
    w.lims.confirm("dlv-000001")
    w.ingest.poll()
    w.ingest.poll()
    for rel in ("S1_R1.fastq.gz", "S1_R2.fastq.gz", "md5sums.txt"):
        w.ingest.on_object(INC, f"{V}/{D}/{rel}")
    assert w.storage.count("copy") == 3 and w.storage.count("delete") == 3
    assert len(files_of(w)) == 3 and w.lims.open_tasks() == []


def test_a_crash_after_copy_is_finished_on_the_next_pass(world):
    w = world
    w.upload("md5sums.txt", md5sums(**{"S1_R1.fastq.gz": R1}))
    name = f"{V}/{D}/S1_R1.fastq.gz"
    w.storage.put(INC, name, R1)
    assert w.ingest.on_object(INC, name).state == "awaiting_association"
    names = w.lims.confirm("dlv-000001")
    lims_send = w.ingest.lims._send

    def fail_on_promoted(method, path, body, params):
        if method == "PUT" and path.endswith("/files") and body["files"][0]["state"] == "promoted":
            raise ConnectionError("LIMS unreachable")
        return lims_send(method, path, body, params)
    w.ingest.lims._send = fail_on_promoted
    with pytest.raises(ConnectionError):
        w.ingest.on_object(INC, name)
    w.ingest.lims._send = lims_send
    dest = f"deliveries/dlv-000001/{names[f'{D}/S1_R1.fastq.gz']}"
    assert w.storage.data(DATA, dest) == R1 and w.storage.data(INC, name) == R1    # copied, LIMS not told, kept
    w.ingest.poll()
    assert files_of(w)[f"{D}/S1_R1.fastq.gz"]["state"] == "promoted" and w.storage.names(INC) == []
    assert w.storage.count("copy") == 3                                 # R1 twice (second finds the copy), manifest


def test_reads_marked_as_no_library_stay_in_incoming(world):
    w = world
    named = {"S1_R1.fastq.gz": R1, "S1_R2.fastq.gz": R2, "Undetermined_R1.fastq.gz": R1 + b"u"}
    for rel, data in named.items():
        w.upload(rel, data)
    assert w.upload("md5sums.txt", md5sums(**named)).state == "awaiting_association"
    _, out = confirm_and_copy(w, ignored=[f"{D}/Undetermined_R1.fastq.gz"])
    assert w.storage.names(INC) == [f"{V}/{D}/Undetermined_R1.fastq.gz"] and not w.storage.held
    assert not any("Undetermined" in n for n in w.storage.names(DATA))
    assert [t["kind"] for t in w.lims.open_tasks()] == ["files_not_kept"]
    again = w.ingest.poll()[0]                       # the leftover waits for a person: one task, nothing copied
    assert again.tasks == out.tasks and again.promoted == [] and w.storage.count("copy") == 3


def test_discarded_reads_are_deleted_from_incoming_after_a_week(world):
    w = world
    named = {"S1_R1.fastq.gz": R1, "S1_R2.fastq.gz": R2, "Undetermined_R1.fastq.gz": R1 + b"u",
             "Undetermined_R2.fastq.gz": R2 + b"u"}
    for rel, data in named.items():
        w.upload(rel, data)
    assert w.upload("md5sums.txt", md5sums(**named)).state == "awaiting_association"
    left = [f"{D}/Undetermined_R1.fastq.gz", f"{D}/Undetermined_R2.fastq.gz"]
    confirm_and_copy(w, ignored=left)
    assert sorted(w.storage.names(INC)) == [f"{V}/{D}/{p.split('/', 1)[1]}" for p in left]
    w.lims.discard("dlv-000001", left[:1])           # one of the two: the other still waits, so does its task
    out = w.ingest.poll()[0]                         # a week's grace first: nothing is deleted yet
    assert out.discarded == [] and len(w.storage.names(INC)) == 2
    assert [t["kind"] for t in w.lims.open_tasks()] == ["files_not_kept"]
    w.lims.discard("dlv-000001", left[1:])           # the last: the LIMS closes the task, the worker opens none
    w.clock.advance(24 * 6)
    out = w.ingest.poll()[0]
    assert out.discarded == [] and len(w.storage.names(INC)) == 2 and w.lims.open_tasks() == []
    w.clock.advance(24 + 1)                          # both deadlines passed
    out = w.ingest.poll()[0]
    assert out.discarded == left and w.storage.names(INC) == [] and w.lims.open_tasks() == []
    assert not any("Undetermined" in n for n in w.storage.names(DATA))
    assert not any(o.discarded for o in w.ingest.poll())   # nothing left to delete


def test_a_renamed_file_is_copied_again_within_the_data_bucket(world):
    if world.lims.name == "real":
        pytest.skip("re-confirmation goes through the LIMS's reopen, tested there")
    w = world
    w.upload("S1_R1.fastq.gz", R1)
    w.upload("md5sums.txt", md5sums(**{"S1_R1.fastq.gz": R1}))
    names, _ = confirm_and_copy(w)
    old = names[f"{D}/S1_R1.fastq.gz"]
    w.lims.files["dlv-000001"][f"{D}/S1_R1.fastq.gz"]["data_name"] = "LIB-2_T-RNA-ILM_SQ00099_S1_R1.fastq.gz"
    w.ingest.poll()
    assert w.storage.data(DATA, "deliveries/dlv-000001/LIB-2_T-RNA-ILM_SQ00099_S1_R1.fastq.gz") == R1
    assert w.storage.data(DATA, f"deliveries/dlv-000001/{old}") == R1          # the earlier copy is never deleted
    assert files_of(w)[f"{D}/S1_R1.fastq.gz"]["data_uri"].endswith("SQ00099_S1_R1.fastq.gz")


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
    props = w.lims.proposals_of("dlv-000001")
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
    assert r.status_code == 200 and r.get_json()["delivery"] == "dlv-000001"
    assert "S1_R1" not in r.get_data(as_text=True)                     # no file names in responses
    assert client.post("/events/storage", json=push(INC, f"{V}/{D}/S1_R1.fastq.gz", "OBJECT_DELETE")).status_code == 204
    assert client.post("/events/storage", json={"message": {}}).status_code == 400
    w.storage.put(INC, f"{V}/{D}/md5sums.txt", md5sums(**{"S1_R1.fastq.gz": R1}))
    r = client.post("/tick", json={"source": "scheduler"})
    assert r.get_json() == {"deliveries": 1, "promoted": 0, "tasks": 0, "hashing": 0, "runs_queued": 0, "runs_launched": 0,
                            "runs_progressed": 0, "runs_succeeded": 0, "runs_failed": 0, "run_problems": 0}
    assert client.post("/events/batch", json={}).status_code == 200      # a wake-up: runs are re-read


# ---------------------------------------------------------------------- large parts uploads: hash jobs

def _hash_world(w, inline_max=10):
    """The world with Batch and a tiny inline limit, so the read files go to hash jobs."""
    from igi_automaton.worker.batch import FakeBatch
    from igi_automaton.worker.checksums import Checksums
    env = {**w.ingest.s.environment, "images": {"worker": "registry.example/worker@sha256:" + "0" * 64},
           "checksums": {"inline_max_bytes": inline_max}}
    s = Settings.build(env)
    w.batch = FakeBatch()
    w.ingest = Ingest(s, w.ingest.lims, w.storage, w.clock, checksums=Checksums(s, w.storage, w.batch))

    def upload(rel, data, folder=D):
        name = f"{V}/{folder}/{rel}"
        w.storage.put(INC, name, data)
        return w.ingest.on_object(INC, name)
    w.upload = upload
    return w


def _run_hash_jobs(w):
    """What the Batch VMs do: run hasher.py against the fake storage, then mark the jobs done."""
    from igi_automaton.worker.checksums import RECORD_PREFIX
    for jid, job in w.batch.jobs.items():
        if w.batch.states[jid] != "RUNNING":
            continue
        src = job.env["IGI_HASH_SOURCE"][5:].partition("/")
        rec = job.env["IGI_HASH_RECORD"][5:].partition("/")
        assert rec[0] == DATA and rec[2].startswith(RECORD_PREFIX)
        data = w.storage.versions.get((src[0], src[2], job.env["IGI_HASH_GENERATION"]))
        if data is not None:
            w.storage.put(rec[0], rec[2], json.dumps({"md5": md5(data), "size": len(data),
                                                      "generation": job.env["IGI_HASH_GENERATION"]}).encode())
        w.batch.states[jid] = "SUCCEEDED"


def test_large_parts_uploads_are_hashed_by_batch_jobs(world):
    w = _hash_world(world)
    w.storage.put(INC, f"{V}/{D}/S1_R1.fastq.gz", R1, composite=True)
    w.storage.put(INC, f"{V}/{D}/S1_R2.fastq.gz", R2, composite=True)
    out = w.upload("md5sums.txt", md5sums(**{"S1_R1.fastq.gz": R1, "S1_R2.fastq.gz": R2}))
    assert out.hashing == 2 and out.promoted == [] and out.state == "receiving"
    assert {f["state"] for p, f in files_of(w).items() if p.endswith(".gz")} == {"landed"}
    assert w.storage.streamed == []                                     # the tick read nothing large
    job = next(iter(w.batch.jobs.values()))
    assert job.args == ["python", "-m", "igi_automaton.worker.hasher"] and job.labels["component"] == "hasher"
    assert "S1_R1" not in job.job_id
    # a second pass while the jobs run starts nothing new
    assert w.ingest.poll()[0].hashing == 2 and len(w.batch.jobs) == 2
    _run_hash_jobs(w)
    out = w.ingest.poll()[0]
    assert out.state == "awaiting_association" and out.hashing == 0
    assert files_of(w)[f"{D}/S1_R1.fastq.gz"]["computed_md5"] == md5(R1)
    assert w.storage.streamed == [] and w.lims.open_tasks() == []


def test_a_hash_record_that_disagrees_is_a_mismatch(world):
    w = _hash_world(world)
    w.storage.put(INC, f"{V}/{D}/S1_R1.fastq.gz", R1 + b"x", composite=True)   # corrupted in transit
    w.upload("md5sums.txt", md5sums(**{"S1_R1.fastq.gz": R1}))
    _run_hash_jobs(w)
    out = w.ingest.poll()[0]
    assert files_of(w)[f"{D}/S1_R1.fastq.gz"]["state"] == "mismatch" and out.promoted == []
    assert [t["kind"] for t in w.lims.open_tasks()] == ["file_mismatch"]


def test_hash_jobs_retry_then_open_a_task(world):
    w = _hash_world(world)
    w.storage.put(INC, f"{V}/{D}/S1_R1.fastq.gz", R1, composite=True)
    w.upload("md5sums.txt", md5sums(**{"S1_R1.fastq.gz": R1}))
    for attempt in range(3):
        assert len(w.batch.jobs) == attempt + 1
        for jid in w.batch.jobs:
            w.batch.states[jid] = "FAILED"                              # the VM was lost; no record
        w.ingest.poll()
    assert len(w.batch.jobs) == 3
    assert [t["kind"] for t in w.lims.open_tasks()] == ["checksum_failed"]
    assert files_of(w)[f"{D}/S1_R1.fastq.gz"]["state"] == "landed"


def test_a_record_for_another_generation_is_ignored(world):
    w = _hash_world(world)
    name = f"{V}/{D}/S1_R1.fastq.gz"
    gen = w.storage.put(INC, name, R1, composite=True)
    from igi_automaton.worker.checksums import record_name
    w.storage.put(DATA, record_name(INC, name, gen), json.dumps({"md5": md5(R1), "size": 1, "generation": gen}).encode())
    out = w.upload("md5sums.txt", md5sums(**{"S1_R1.fastq.gz": R1}))
    assert out.hashing == 1                                             # the bad record is not trusted


def test_small_parts_uploads_are_read_in_the_tick(world):
    w = _hash_world(world, inline_max=1 << 20)
    w.storage.put(INC, f"{V}/{D}/S1_R1.fastq.gz", R1, composite=True)
    out = w.upload("md5sums.txt", md5sums(**{"S1_R1.fastq.gz": R1}))
    assert out.state == "awaiting_association" and w.batch.jobs == {}
    assert len(w.storage.streamed) == 1


def test_hasher_records_the_generation(tmp_path):
    from igi_automaton.worker import hasher

    class Blob:
        def __init__(self, store, bucket, name, generation=None):
            self.store, self.key, self.generation = store, (bucket, name), generation
            self.md5_hash, self.size = None, None

        def exists(self):
            return self.key in self.store

        def reload(self):
            from google.api_core.exceptions import NotFound
            if self.key not in self.store:
                raise NotFound("gone")
            self.size = len(self.store[self.key])

        def download_as_bytes(self, start, end, checksum):
            return self.store[self.key][start:end + 1]

        def upload_from_string(self, body, content_type, if_generation_match):
            self.store[self.key] = body.encode()

    class Client:
        def __init__(self):
            self.store = {(INC, "a/b.fastq.gz"): R1}

        def bucket(self, b):
            c = self

            class Bk:
                def blob(self, name, generation=None):
                    return Blob(c.store, b, name, generation)
            return Bk()

    c = Client()
    rec_name = f"checksums/{INC}/a/b.fastq.gz.g7.json"
    assert hasher.run(c, f"gs://{INC}/a/b.fastq.gz", "7", f"gs://{DATA}/{rec_name}") == 0
    rec = json.loads(c.store[(DATA, rec_name)])
    assert rec == {"md5": md5(R1), "size": len(R1), "generation": "7"}
    assert hasher.run(c, f"gs://{INC}/gone", "8", f"gs://{DATA}/checksums/x.g8.json") == 0   # replaced: nothing to do


def test_parallel_md5_reads_ranges_in_order():
    from igi_automaton.worker import hasher
    import random
    data = bytes(random.Random(1).randrange(256) for _ in range(10_007))

    class Blob:
        def download_as_bytes(self, start, end, checksum):
            import time
            time.sleep(random.random() / 1000)                          # finish out of order
            return data[start:end + 1]
    for chunk, streams in ((1000, 4), (3, 7), (20_000, 2), (10_007, 1)):
        assert hasher.parallel_md5(Blob(), len(data), chunk, streams) == (md5(data), len(data))
    assert hasher.parallel_md5(Blob(), len(data) + 5, 1000, 3)[0] is None   # short object: no checksum


# ---------------------------------------------------------------------- sample sheets

def test_sample_sheet_parsing():
    from igi_automaton.worker import samplesheets as ss
    assert ss.is_sheet_name("D/sample_sheet.tsv") and ss.is_sheet_name("D/SampleSheet.csv") and ss.is_sheet_name("D/x.sample_map.tsv")
    assert not ss.is_sheet_name("D/md5sums.txt") and not ss.is_sheet_name("D/sample_sheet.tsv.md5")
    text = ("# a comment\nFile\tOutput_ID\tlims_number\tlibrary_type\tnotes\n"
            "000065/wes_R?.fastq.gz\tSQ00001\t000065\tad-wes-tumor\tx\n"
            "/abs/outside.fastq.gz\tSQ00002\t\t\t\n"
            "000065/wgs_R1.fastq.gz\tSQ2\t\t\t\n"
            "000065/wgs_R2.fastq.gz\tSQ00003\t65\t\t\n")
    entries, problems = ss.parse("D/sub/sample_sheet.tsv", text)
    assert [(e.pattern, e.output_id, e.lims_number, e.library_type) for e in entries] == [
        ("D/sub/000065/wes_R?.fastq.gz", "SQ00001", "000065", "ad-wes-tumor"), ("D/sub/000065/wgs_R2.fastq.gz", "SQ00003", None, None)]
    assert len(problems) == 3
    assert ss.parse("D/samplesheet.csv", "file,output_id\na.bam,SQ00004\n")[0][0].pattern == "D/a.bam"
    assert ss.parse("D/samplesheet.csv", "name,id\na.bam,SQ00004\n") == ([], ["the header needs a file column and an output_id column"])
    two = ss.parse("D/sample_sheet.tsv", "file\toutput_id\n*.bam\tSQ00001\nx.bam\tSQ00002\n")[0]
    got, problems = ss.assign(["D/x.bam", "D/y.bam", "D/z.fastq.gz"], two)
    assert {p: e.output_id for p, e in got.items()} == {"D/y.bam": "SQ00001"} and len(problems) == 1


def test_a_sample_sheet_added_later_maps_files_to_their_libraries(world):
    w = world
    tube = w.lims.tube() if w.lims.name == "real" else "000042"
    gex, tcr = w.lims.submit([("SQ00001", tube, "ar-gex-tumor"), ("SQ00002", tube, "ar-tcr-tumor")])
    named = {f"{tube}/GEX_R1.fastq.gz": R1, f"{tube}/GEX_R2.fastq.gz": R2,
             f"{tube}/TCR_R1.fastq.gz": R1 + b"g", f"{tube}/TCR_R2.fastq.gz": R2 + b"g"}
    for rel, data in named.items():
        w.upload(rel, data)
    out = w.upload("md5sums.txt", md5sums(**named))
    assert out.state == "awaiting_association" and out.proposals == 2
    assert {p.get("library_id") for p in w.lims.proposals_of("dlv-000001")}.isdisjoint({gex, tcr})   # one tube, two ILM libraries
    sheet = (f"file\toutput_id\tlims_number\tlibrary_type\n"
             f"{tube}/GEX_R?.fastq.gz\tSQ00001\t{tube}\tar-gex-tumor\n"
             f"{tube}/TCR_R1.fastq.gz\tSQ00002\t\t\n{tube}/TCR_R2.fastq.gz\tSQ00002\t\t\n").encode()
    out = w.upload("sample_sheet.tsv", sheet)
    assert out.state == "receiving"                                      # not checksummed yet: waits
    out = w.upload("sample_sheet.tsv.md5", f"{md5(sheet)}  sample_sheet.tsv\n".encode())
    assert out.state == "awaiting_association" and out.proposals == 2
    props = w.lims.proposals_of("dlv-000001")
    files = {p["library_id"]: sorted(p["files"]) for p in props}
    assert files[gex] == [f"{D}/{tube}/GEX_R1.fastq.gz", f"{D}/{tube}/GEX_R2.fastq.gz"]
    assert files[tcr] == [f"{D}/{tube}/TCR_R1.fastq.gz", f"{D}/{tube}/TCR_R2.fastq.gz"]
    if w.lims.name == "fake":
        assert {p["evidence"] for p in props} == {"sample_sheet"}
    assert files_of(w)[f"{D}/sample_sheet.tsv"]["state"] == "verified"   # kept with the delivery, not associated


def test_a_sample_sheet_that_contradicts_the_library_is_not_used():
    from igi_automaton import contracts
    from igi_automaton.worker import samplesheets as ss
    types = {t["code"]: t for t in contracts.library_types()}
    libs = [{"library_id": 1, "state": "submitted", "delivery_id": None, "output_id": "SQ00001", "submitted_tube": "000065",
             "lims_number": "000065", "library_type": "ad-wes-tumor"}]
    reads = [{"incoming_path": "D/a_R1.fastq.gz"}, {"incoming_path": "D/a_R2.fastq.gz"}]
    for extra, matched in (("\t000065\tad-wes-tumor", True), ("\t000065\tad-wgs-tumor", False), ("\t000066\t", False)):
        entries = ss.parse("D/sample_sheet.tsv", f"file\toutput_id\tlims_number\tlibrary_type\na_R?.fastq.gz\tSQ00001{extra}\n")[0]
        sheet, _ = ss.assign([r["incoming_path"] for r in reads], entries)
        [p] = propose(reads, libs, types, sheet)
        assert (p.get("library_id") == 1) is matched
        assert p["evidence"] == ("sample_sheet" if matched else "none")
    # a name that carries another output ID wins over nothing: the two disagree, so a person decides
    entries = ss.parse("D/sample_sheet.tsv", "file\toutput_id\nSQ00009_R?.fastq.gz\tSQ00001\n")[0]
    reads = [{"incoming_path": "D/SQ00009_R1.fastq.gz"}, {"incoming_path": "D/SQ00009_R2.fastq.gz"}]
    sheet, _ = ss.assign([r["incoming_path"] for r in reads], entries)
    [p] = propose(reads, libs, types, sheet)
    assert "library_id" not in p and p["evidence"] == "none"


def test_files_of_a_library_whose_data_arrived_are_proposed_as_a_topup():
    from igi_automaton import contracts
    types = {t["code"]: t for t in contracts.library_types()}
    delivered = [{"library_id": 4, "state": "eligible", "output_id": "SQ00004", "topup_of": None},
                 {"library_id": 8, "state": "blocked", "output_id": "SQ00008", "topup_of": 4}]
    for sq, root in (("SQ00004", 4), ("SQ00008", 4)):                   # a top-up of a top-up is the library's too
        reads = [{"incoming_path": f"D/{sq}_S1_L002_R1_001.fastq.gz"}, {"incoming_path": f"D/{sq}_S1_L002_R2_001.fastq.gz"}]
        [p] = propose(reads, [], types, None, delivered)
        assert p["topup_of"] == root and "library_id" not in p and p.get("output_id") is None
    [p] = propose([{"incoming_path": "D/SQ00005_R1.fastq.gz"}, {"incoming_path": "D/SQ00005_R2.fastq.gz"}], [], types,
                  None, delivered)
    assert "topup_of" not in p and p["output_id"] == "SQ00005"                # an output ID the LIMS does not know
