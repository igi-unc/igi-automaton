"""WP5 runs: quick-qc results to LIMS QC posts, the RAFT runner around a fake RAFT, and the worker's run
loop (queue QC, launch on Batch, follow, judge) against the real LIMS when IGI_LIMS_DIR names a checkout."""
from __future__ import annotations

import io
import json
import os
import re
from pathlib import Path

import pytest

from igi_automaton import contracts, runner_raft
from igi_automaton.gcs import FakeGcs
from igi_automaton.worker import batch as B
from igi_automaton.worker.lims import Lims
from igi_automaton.worker.qc_results import results
from igi_automaton.worker.runs import Runs
from igi_automaton.worker.settings import Settings

FX = Path(__file__).parent / "fixtures" / "quick_qc"
DATA, WF, RES, REFS = "example-data", "example-workflows", "example-results", "example-refs"
IMAGE = "us-east1-docker.pkg.dev/example/igi/runner-raft@sha256:" + "a" * 64
MD5 = "0" * 32


# ---------------------------------------------------------------- quick-qc -> LIMS QC results

def test_quick_qc_report_becomes_lims_results():
    out = results((FX / "qc_samples.tsv").read_text(), (FX / "qc_checks.tsv").read_text(), {9: "ar-rna-tumor"},
                  "identity.same_person", {9: {"input_reads": 4000000, "frac_q20": 1.0, "bad key!": 1, "nan": float("nan")}})
    r = out[9]
    assert r["library"] == "L9" and r["qc_status"] == "FAIL" and r["status_reason"] == "failed: reads.coverage"
    checks = {c["check"]: c for c in r["checks"]}
    assert checks["reads.coverage"]["status"] == "FAIL" and checks["reads.coverage"]["expected"] == ">= 20,000,000"
    # quick-qc's WARN "no somalier profile" (an only library) is NA for the gate's check; the original is kept
    assert checks["identity.patient"]["status"] == "WARN"
    assert checks["identity.same_person"]["status"] == "NA"
    assert r["metrics"] == {"qq.input_reads": 4000000, "qq.frac_q20": 1.0}
    assert results((FX / "qc_samples.tsv").read_text(), None, {7: "ad-wes-tumor"}, "identity.same_person") == {}


def test_identity_is_not_judged_for_unassessable_types():
    from igi_automaton.worker.qc_results import not_assessable
    r = {"library": "L13", "qc_status": "WARN", "status_reason": None, "checks": [
        {"check": "reads.type", "status": "PASS", "observed": "150 bp median", "expected": "short-read", "reason": None},
        {"check": "identity.patient", "status": "WARN", "observed": "9 sites", "expected": ">= 500", "reason": "too few"},
        {"check": "identity.same_person", "status": "NA", "observed": "9 sites", "expected": ">= 500", "reason": None}]}
    not_assessable(r, "ar-tcr-tumor")
    c = {x["check"]: x for x in r["checks"]}
    assert r["qc_status"] == "PASS" and r["status_reason"] is None
    assert c["identity.patient"]["status"] == "NA"
    assert c["identity.patient"]["reason"] == "not assessed for ar-tcr-tumor; quick-qc said WARN: too few"
    # another check's failure still counts
    r = {"library": "L13", "qc_status": "FAIL", "status_reason": "failed: reads.coverage,identity.patient", "checks": [
        {"check": "reads.coverage", "status": "FAIL", "reason": None},
        {"check": "identity.patient", "status": "FAIL", "reason": None},
        {"check": "identity.same_person", "status": "FAIL", "reason": None}]}
    not_assessable(r, "ar-tcr-tumor")
    assert r["qc_status"] == "FAIL" and r["status_reason"] == "failed: reads.coverage"
    assert {x["status"] for x in r["checks"] if x["check"].startswith("identity.")} == {"NA"}


def test_a_vdj_library_judged_by_its_cells_keeps_its_identity_verdict():
    from igi_automaton.worker.qc_results import not_assessable
    r = {"library": "L13", "qc_status": "FAIL", "status_reason": "failed: identity.patient", "checks": [
        {"check": "identity.cell_barcodes", "status": "FAIL", "reason": "different cells"},
        {"check": "identity.patient", "status": "FAIL", "reason": "from cell barcodes: different cells"},
        {"check": "identity.same_person", "status": "FAIL", "reason": "from cell barcodes: different cells"}]}
    not_assessable(r, "ar-tcr-tumor")
    assert r["qc_status"] == "FAIL" and {x["status"] for x in r["checks"]} == {"FAIL"}
    # without a single-cell RNA library to compare with, quick-qc says NA and the type rule applies as before
    r = {"library": "L13", "qc_status": "WARN", "status_reason": None, "checks": [
        {"check": "identity.cell_barcodes", "status": "NA", "reason": None},
        {"check": "identity.patient", "status": "WARN", "reason": "too few"}]}
    not_assessable(r, "ar-tcr-tumor")
    assert r["qc_status"] == "PASS" and r["checks"][1]["status"] == "NA"


def test_dna_sex_is_compared_with_the_recorded_sex():
    from igi_automaton.worker.qc_results import inferred_sex, recorded_sex
    base = lambda: {"library": "L7", "qc_status": "PASS", "status_reason": None,
                    "checks": [{"check": "reads.type", "status": "PASS", "reason": None}]}
    assert recorded_sex(base(), "male", None)["checks"][-1]["check"] == "reads.type"          # nothing recorded
    assert recorded_sex(base(), "male", "unknown")["qc_status"] == "PASS"
    r = recorded_sex(base(), "male", "male")
    assert r["qc_status"] == "PASS" and r["checks"][-1] == {"check": "identity.sex_recorded", "status": "PASS",
                                                            "observed": "male", "expected": "male", "reason": None}
    r = recorded_sex(base(), "female", "male")
    assert r["qc_status"] == "FAIL" and r["status_reason"] == "failed: identity.sex_recorded"
    assert r["checks"][-1]["reason"] == "the reads look female but the participant is recorded as male"
    r = recorded_sex(base(), "", "female")
    assert r["qc_status"] == "PASS" and r["checks"][-1]["status"] == "NA"
    assert inferred_sex((FX / "qc_samples.tsv").read_text(), {9: "ar-rna-tumor", 3: "nope"}) == {9: "female"}


# ---------------------------------------------------------------- the runner

def spec(**over):
    s = {"schema_version": 1, "run_id": "wrk-000001", "attempt": 1, "workflow": "qc", "version": "1.0.0-dev",
         "runner": "raft", "participant": "P105", "idempotency_key": "b" * 64,
         "libraries": [{"library_id": 9, "lims_number": "000087", "library_type": "ar-rna-tumor", "output_id": "SQ00009",
                        "files": [{"uri": f"gs://{DATA}/deliveries/dlv-000001/SQ00009_S1_L001_R{i}_001.fastq.gz", "md5": MD5}
                                  for i in (1, 2)]}],
         "workflows_uri": f"gs://{WF}/projects/wrk-000001/", "results_uri": f"gs://{RES}/P105/qc/wrk-000001/",
         "params": {}, "bypasses": []}
    s.update(over)
    return s


class FakeProc:
    """RAFT as the runner sees it: lines on stdout, an exit code. on_end runs before the last line (outputs)."""

    def __init__(self, lines, code=0, on_end=None):
        self._lines, self.returncode, self.on_end = lines, None, on_end
        self._code = code
        self.stdout = self._gen()
        self.killed = False

    def _gen(self):
        for l in self._lines:
            if l.startswith("[dc/4bc580]") and self.on_end:
                self.on_end()
            yield l + "\n"
        self.returncode = self._code

    def poll(self):
        return self.returncode

    def wait(self):
        return self._code

    def kill(self):
        self.killed = True
        self.returncode = -9


def runner_world(tmp_path, lines, code=0, publish=True, trace=("COMPLETED",) * 2 + ("CACHED",) * 17, session="OK"):
    gcs = FakeGcs()
    s = spec()
    for f in s["libraries"][0]["files"]:
        gcs.objects[f["uri"]] = b""                       # md5 of b"" is not MD5: fix the spec to match
    import hashlib
    for f in s["libraries"][0]["files"]:
        f["md5"] = hashlib.md5(b"").hexdigest()
    spec_uri = s["results_uri"] + "_run/run_spec.json"
    gcs.write_json(spec_uri, s)
    (tmp_path / ".raft.cfg").write_text("{}")             # skip `raft setup -d`
    out = f"{s['workflows_uri']}outputs/qc/"

    def write_outputs():
        if publish:
            gcs.objects[out + "qc_report/qc_samples.tsv"] = (FX / "qc_samples.tsv").read_bytes()
            gcs.objects[out + "IGI/P105/ar-rna-tumor/qc/IGI__P105__ar-rna-tumor.metrics.json"] = b'{"input_reads": 4}'
    calls = []

    def popen(cmd, **kw):
        calls.append((cmd, kw.get("env")))
        if "--setup-only" in cmd:                                   # step 1 makes the local project
            (tmp_path / "projects" / "wrk-000001" / "workflow").mkdir(parents=True, exist_ok=True)
            return FakeProc(["Module setup complete. Configured modules and dependencies are ready."])
        logs = tmp_path / "projects" / "wrk-000001" / "logs"       # the trace RAFT's -with-trace leaves
        logs.mkdir(parents=True, exist_ok=True)
        rows = ["task_id\thash\tnative_id\tname\tstatus\texit"] + \
               [f"{i}\tab/12345{i}\tj{i}\tt{i}\t{st}\t0" for i, st in enumerate(trace)]
        (logs / "trace-20261210.txt").write_text("\n".join(rows) + "\n")
        (logs / ".nextflow").mkdir(exist_ok=True)                     # Nextflow's verdict on the session
        if session is not None:
            (logs / ".nextflow" / "history").write_text(
                f"2026-12-10 22:30:00\t28m\tfestering_boyd\t{session}\t0b7fd73b56\t9f8e7d6c-aaaa-bbbb-cccc-ddddeeeeffff\tnextflow run main.nf\n")
        return FakeProc(lines, code, write_outputs)
    env = {"IGI_GCP_PROJECT": "example-project", "IGI_GCP_REGION": "us-east1", "IGI_REFS_URI": f"gs://{REFS}/raft",
           "IGI_RUNNER_IMAGE": IMAGE, "IGI_BATCH_SUBNETWORK": "projects/example-project/regions/us-east1/subnetworks/igi"}
    return gcs, s, spec_uri, popen, env, calls


# what RAFT prints with NXF_ANSI_LOG=false (seen on Batch, 2026-12-10)
OK_LINES = ["RAFT v1.5.3", "N E X T F L O W  ~  version 26.04.6",
            "[skipping] Stored process > manifest_to_qc:qc_tenx_whitelists",
            "[skipping] Stored process > manifest_to_qc:minimap2_index",
            "[29/745eef] Submitted process > manifest_to_qc:qc_resolve_inputs (1)",
            "[dc/4bc580] Submitted process > manifest_to_qc:qc_report (1)"]


def test_runner_publishes_outputs_and_status(tmp_path, monkeypatch):
    monkeypatch.setattr(runner_raft.subprocess, "run", lambda *a, **k: type("R", (), {"stdout": "version 26.04.6"})())
    gcs, s, spec_uri, popen, env, calls = runner_world(tmp_path, OK_LINES)
    assert runner_raft.run(spec_uri, gcs=gcs, env=env, popen=popen, home=tmp_path) == 0
    cmd, penv = calls[0]
    assert penv["NXF_ANSI_LOG"] == "false" and cmd[-1] == "--setup-only"
    run_cmd = calls[1][0]
    assert run_cmd[:4] == ["raft", "run", "-p", "wrk-000001"] and "-w" not in run_cmd and "-i" not in run_cmd
    assert run_cmd[run_cmd.index("--project-bucket") + 1] == f"gs://{WF}" and "--setup-only" not in run_cmd
    assert cmd[:5] == ["raft", "run", "-p", "wrk-000001", "-w"] and "-i" in cmd
    # the reads are read where they are: RAFT gets their folder, in place, and nothing is copied
    assert cmd[cmd.index("--fastqs-bucket") + 1] == f"gs://{DATA}/deliveries/dlv-000001" and "--fastqs-in-place" in cmd
    assert "--bams-bucket" not in cmd
    assert not [u for u in gcs.objects if u.startswith(f"gs://{WF}/") and u.endswith(".fastq.gz")]
    assert "igi-run=wrk-000001" in cmd and "igi-participant=p105" in cmd
    manifest = (tmp_path / "igi.manifest").read_text()
    assert "P105\tIGI\tar-rna-tumor\tSQ00009_S1_L001\tRNA-Seq\tFALSE" in manifest
    profile = (tmp_path / ".nextflow" / "config").read_text()
    assert "google.batch.subnetwork = 'projects/example-project/regions/us-east1/subnetworks/igi'" in profile
    assert "google.batch.spot = true" in profile and "maxSpotAttempts = 5" in profile
    run_dir = s["results_uri"] + "_run/"
    status = gcs.read_json(run_dir + "status.json")
    contracts.validate("run_status", status)
    assert status["state"] == "succeeded" and status["detail"]["phase"] == "summarizing"
    assert status["detail"]["tasks_completed"] == 21 and status["detail"]["tasks_cached"] == 19
    outputs = gcs.read_json(run_dir + "outputs.json")
    contracts.validate("run_outputs", outputs)
    kinds = {f["uri"].rsplit("/", 1)[1]: (f["kind"], f.get("library_id")) for f in outputs["files"]}
    assert kinds["qc_samples.tsv"] == ("qc.qc_report", None)
    assert kinds["IGI__P105__ar-rna-tumor.metrics.json"][1] == 9
    assert all(f["uri"].startswith(s["results_uri"]) for f in outputs["files"])
    versions = gcs.read_json(run_dir + "versions.json")
    contracts.validate("run_versions", versions)
    assert versions["engine"]["version"] == "26.04.6" and versions["runner_image"] == IMAGE
    # logs kept with the run: RAFT's console and Nextflow's logs/ folder
    logs = run_dir + "logs/"
    console = gcs.read_text(logs + "raft-console.log")
    assert "Module setup complete" in console and "[dc/4bc580] Submitted process" in console
    assert logs + "trace-20261210.txt" in gcs.objects and logs + ".nextflow/history" in gcs.objects
    # the live view the LIMS run page shows: the console's tail and the trace's tasks, written once more at the end
    live = gcs.read_json(run_dir + "live.json")
    contracts.validate("run_live", live)
    assert live["console"][-1] == console.rstrip("\n").split("\n")[-1] and live["console_lines"] == len(console.rstrip("\n").split("\n"))
    assert live["task_counts"] == {"COMPLETED": 2, "CACHED": 17} and live["tasks"][0] == {"name": "t0", "status": "COMPLETED", "exit": "0"}


def test_runner_trusts_nextflow_history_not_raft_exit_code(tmp_path, monkeypatch):
    """RAFT 1.5.3 exits 0 when Nextflow fails: the session's history line decides."""
    monkeypatch.setattr(runner_raft.subprocess, "run", lambda *a, **k: type("R", (), {"stdout": ""})())
    gcs, s, spec_uri, popen, env, calls = runner_world(tmp_path, OK_LINES, code=0, session="ERR")
    assert runner_raft.run(spec_uri, gcs=gcs, env=env, popen=popen, home=tmp_path) == 1
    st = gcs.read_json(s["results_uri"] + "_run/status.json")
    assert st["state"] == "failed" and st["detail"]["code"] == "engine_failed"
    assert gcs.read_json(s["results_uri"] + "_run/outputs.json") is None
    assert "[29/745eef]" in gcs.read_text(s["results_uri"] + "_run/logs/raft-console.log")  # failures keep logs too


def test_runner_reports_an_engine_failure(tmp_path):
    lines = ["[ab/123456] Submitted process > manifest_to_qc:somalier_relate (qc/cohort)",
             "ERROR ~ Error executing process > 'manifest_to_qc:somalier_relate (qc/cohort)'", "",
             "Caused by:", "  Process `manifest_to_qc:somalier_relate (qc/cohort)` terminated with an error exit status (1)",
             "", "-- Check '.nextflow.log' file for details"]
    gcs, s, spec_uri, popen, env, _ = runner_world(tmp_path, lines, code=1, trace=("COMPLETED",) * 19 + ("FAILED",))
    assert runner_raft.run(spec_uri, gcs=gcs, env=env, popen=popen, home=tmp_path) == 1
    status = gcs.read_json(s["results_uri"] + "_run/status.json")
    contracts.validate("run_status", status)
    assert status["state"] == "failed" and status["detail"]["code"] == "engine_failed"
    assert "terminated with an error exit status" in status["detail"]["message"]
    assert status["detail"]["tasks_completed"] == 19
    assert gcs.read_json(s["results_uri"] + "_run/outputs.json") is None


def test_runner_resumes_the_last_session_and_fixes_batch_python(tmp_path, monkeypatch):
    """A fresh VM has no .nextflow/history, so RAFT's -resume resumes nothing: the session id is kept in the
    bucket and named on the next run. Batch sets CLOUDSDK_PYTHON=/usr/bin/python3, which this image lacks."""
    monkeypatch.setattr(runner_raft.subprocess, "run", lambda *a, **k: type("R", (), {"stdout": ""})())
    gcs, s, spec_uri, popen, env, calls = runner_world(tmp_path, OK_LINES)
    sess = f"{s['workflows_uri']}nextflow-session"
    old = "0a1b2c3d-1111-2222-3333-444455556666"
    gcs.write_text(sess, old + "\n")
    env["CLOUDSDK_PYTHON"] = "/nonexistent/python3"
    assert runner_raft.run(spec_uri, gcs=gcs, env=env, popen=popen, home=tmp_path) == 0
    assert len(calls) == 2
    cmd, penv = calls[-1]
    assert cmd[-2] == "--no-resume" and re.fullmatch(rf"--nf-params=-resume {old} -name igi-wrk-000001-\d+", cmd[-1]) and penv["NXF_IGNORE_RESUME_HISTORY"] == "true"
    assert not (tmp_path / "projects" / "wrk-000001" / "logs" / ".nextflow" / "history").read_text().count(old)
    assert penv["CLOUDSDK_PYTHON"] != "/nonexistent/python3"
    assert gcs.read_text(sess).strip() == "9f8e7d6c-aaaa-bbbb-cccc-ddddeeeeffff"     # this run's session, for the next


def test_runner_judges_a_resumed_session_by_raft_copy_back(tmp_path, monkeypatch):
    """A session resumed by id writes no history line; RAFT's copy-back (only after Nextflow exits 0) decides."""
    monkeypatch.setattr(runner_raft.subprocess, "run", lambda *a, **k: type("R", (), {"stdout": ""})())
    for lines, want in ((OK_LINES + ["qc local sync scan complete: 1/10 file(s) selected from gs://x/outputs/qc."], 0),
                        (OK_LINES, 1)):
        home = tmp_path / str(want)
        home.mkdir()
        gcs, s, spec_uri, popen, env, calls = runner_world(home, lines, session=None)
        assert runner_raft.run(spec_uri, gcs=gcs, env=env, popen=popen, home=home) == want


def test_runner_without_a_saved_session_lets_raft_resume(tmp_path, monkeypatch):
    monkeypatch.setattr(runner_raft.subprocess, "run", lambda *a, **k: type("R", (), {"stdout": ""})())
    gcs, s, spec_uri, popen, env, calls = runner_world(tmp_path, OK_LINES)
    assert runner_raft.run(spec_uri, gcs=gcs, env=env, popen=popen, home=tmp_path) == 0
    cmd, penv = calls[-1]
    assert "--no-resume" not in cmd and "NXF_IGNORE_RESUME_HISTORY" not in penv


def test_runner_resumes_a_stopped_run_from_its_cache(tmp_path, monkeypatch):
    """A cancelled run never saved its session id; its cloud cache folder names the session."""
    monkeypatch.setattr(runner_raft.subprocess, "run", lambda *a, **k: type("R", (), {"stdout": ""})())
    gcs, s, spec_uri, popen, env, calls = runner_world(tmp_path, OK_LINES)
    cache = s["workflows_uri"] + "nextflow-cache/"
    big, small = "d2363082-6b07-437a-9166-7e0c7505db7f", "0f0e0d0c-0b0a-4909-8807-060504030201"
    for i in range(3):
        gcs.objects[f"{cache}{big}/{i:032x}"] = b"x"
    gcs.objects[f"{cache}{small}/{0:032x}"] = b"x"
    gcs.objects[f"{cache}not-a-session/x"] = b"x"
    assert runner_raft.run(spec_uri, gcs=gcs, env=env, popen=popen, home=tmp_path) == 0
    cmd, penv = calls[-1]
    assert any(c.startswith(f"--nf-params=-resume {big} ") for c in cmd) and penv["NXF_IGNORE_RESUME_HISTORY"] == "true"


def test_runner_refuses_a_prefix_that_would_pick_up_another_file(tmp_path):
    """RAFT finds reads by name prefix under the folder: an index read, an ignored file or a later delivery that
    starts with a library's prefix would silently become its input."""
    gcs, s, spec_uri, popen, env, calls = runner_world(tmp_path, OK_LINES)
    gcs.objects[f"gs://{DATA}/deliveries/dlv-000001/SQ00009_S1_L001_I1_001.fastq.gz"] = b""
    assert runner_raft.run(spec_uri, gcs=gcs, env=env, popen=popen, home=tmp_path) == 1
    st = gcs.read_json(s["results_uri"] + "_run/status.json")["detail"]
    assert st["code"] == "inputs_ambiguous" and "SQ00009: 1 other file(s)" in st["message"] and not calls


def test_run_command_passes_prior_identity_with_the_resume_flags():
    wf = {"prior_identity_param": "quick_qc$manifest_to_qc$prior_identity"}
    s = spec(prior_identity=f"gs://{RES}/P105/qc/wrk-000001/_run/prior/")
    env = {"IGI_REFS_URI": f"gs://{REFS}/raft"}
    cmd = runner_raft.run_command(s, env, {}, ["--no-resume", "--nf-params=-resume abc -name igi-wrk-000001-1"], wf)
    assert cmd[-2:] == ["--no-resume", "--nf-params=-resume abc -name igi-wrk-000001-1 "
                        f"--quick_qc$manifest_to_qc$prior_identity gs://{RES}/P105/qc/wrk-000001/_run/prior/"]
    cmd = runner_raft.run_command(s, env, {}, [], wf)
    assert cmd[-1] == f"--nf-params=--quick_qc$manifest_to_qc$prior_identity gs://{RES}/P105/qc/wrk-000001/_run/prior/"
    assert not any(a.startswith("--nf-params") for a in runner_raft.run_command(spec(), env, {}, [], wf))
    assert not any(a.startswith("--nf-params") for a in runner_raft.run_command(s, env, {}, [], {}))


class PriorLims:
    """Just what Runs.prior_libraries asks the LIMS."""
    def __init__(self, libraries, runs):
        self.libs, self.all_runs = libraries, runs

    def participant_libraries(self, participant):
        return {"participant": participant, "libraries": self.libs}

    def runs(self, states=None, workflow=None, participant=None):
        return self.all_runs


def test_a_qc_run_compares_with_the_earlier_libraries_that_passed():
    env = {"gcp": {"project_id": "example-project", "region": "us-east1"},
           "buckets": {"incoming": "example-incoming", "data": DATA, "workflows": WF, "results": RES, "refs": REFS},
           "images": {"runner_raft": IMAGE}}
    ok = {"status": "pass", "run_id": "wrk-000006"}
    libs = [{"library_id": 1, "library_type": "nd-wes-normal", "state": "eligible", "qc": ok, "identity": {"status": "PASS"}},
            {"library_id": 2, "library_type": "ad-wes-tumor", "state": "eligible", "qc": ok, "identity": {"status": "PASS"}},
            {"library_id": 3, "library_type": "ar-tcr-tumor", "state": "eligible", "qc": ok, "identity": {"status": "NA"}},
            {"library_id": 4, "library_type": "ar-rna-tumor", "state": "blocked", "qc": {"status": "warn", "run_id": "wrk-000006"},
             "identity": {"status": "PASS"}},
            {"library_id": 5, "library_type": "ad-wgs-tumor", "state": "eligible", "qc": {"status": "warn", "run_id": "wrk-000006"},
             "identity": {"status": "PASS"}},                                      # admitted by a QC bypass
            {"library_id": 6, "library_type": "ar-ont-tumor", "state": "eligible", "qc": ok, "identity": {"status": "PASS"}},
            {"library_id": 7, "library_type": "ar-gex-tumor", "state": "eligible", "qc": ok, "identity": {"status": "PASS"}}]
    old = f"gs://{RES}/P105/qc/wrk-000006/"
    gcs = FakeGcs()
    qc = old + "IGI/P105/{0}/qc/IGI__P105__{0}"
    gcs.write_json(old + "_run/outputs.json", {"files": [
        {"uri": qc.format("nd-wes-normal") + ".somalier_extract.gz", "library_id": 1},
        {"uri": qc.format("nd-wes-normal") + ".identity.pileup", "library_id": 1},
        {"uri": qc.format("ad-wes-tumor") + ".somalier_extract.gz", "library_id": 2},
        {"uri": qc.format("ad-wes-tumor") + ".metrics.json", "library_id": 2},
        {"uri": qc.format("ar-gex-tumor") + ".somalier_extract.gz", "library_id": 7},
        {"uri": qc.format("ar-gex-tumor") + ".barcodes.tsv.gz", "library_id": 7}]})   # L6: no profile published
    runs_ = [{"run_id": "wrk-000006", "state": "succeeded", "results_uri": old}]
    r = Runs(Settings.build(env), PriorLims(libs, runs_), gcs, B.FakeBatch())
    run = {"run_id": "wrk-000009", "workflow": "qc", "participant": "P105", "input_library_ids": [4]}
    folder = r.write_prior_identity(run, f"gs://{RES}/P105/qc/wrk-000009/")
    assert folder == f"gs://{RES}/P105/qc/wrk-000009/_run/prior/"
    rows = [l.split("\t") for l in gcs.read_text(folder + "prior_samples.tsv").splitlines()]
    head = rows[0]
    got = [dict(zip(head, x)) for x in rows[1:]]
    assert [(g["Run_Name"], g["Normal"], g["Sequencing_Method"], g["Label"]) for g in got] == [
        ("nd-wes-normal", "TRUE", "WES", "lib-000001, QC wrk-000006"), ("ad-wes-tumor", "FALSE", "WES", "lib-000002, QC wrk-000006"),
        ("ar-gex-tumor", "FALSE", "scRNA-Seq", "lib-000007, QC wrk-000006")]
    assert got[0]["somalier_extract"].endswith("IGI__P105__nd-wes-normal.somalier_extract.gz")
    assert got[0]["pileup"].endswith(".identity.pileup") and got[1]["pileup"] == ""
    # a single-cell library's cell barcodes, for quick-qc's VDJ check (identity.cell_barcodes)
    assert [g["barcodes"] for g in got[:2]] == ["", ""] and got[2]["barcodes"].endswith("IGI__P105__ar-gex-tumor.barcodes.tsv.gz")
    assert {"Dataset", "Patient_Name", "Run_Name", "Sequencing_Method", "somalier_extract"} <= set(head)
    # the input itself is never an earlier library; a run with no earlier libraries gets no folder
    assert r.write_prior_identity(dict(run, input_library_ids=[1, 2, 7]), f"gs://{RES}/P105/qc/wrk-000010/") is None
    assert r.write_prior_identity(dict(run, workflow="rna_quant"), f"gs://{RES}/P105/qc/wrk-000011/") is None


def test_input_roots_and_projects():
    s = spec(libraries=[
        {"library_id": 5, "lims_number": "000066", "library_type": "ad-ont-wgs-tumor",
         "files": [{"uri": f"gs://{DATA}/deliveries/dlv-000002/000066/x_tumor_ont_wgs.fastq.gz", "md5": MD5}]},
        {"library_id": 6, "lims_number": "000066", "library_type": "ad-hifi-wgs-tumor",
         "files": [{"uri": f"gs://{DATA}/deliveries/dlv-000002/000066/x_tumor_hifi.bam", "md5": MD5}]},
        {"library_id": 8, "lims_number": "000070", "library_type": "nd-hifi-wgs-normal",
         "files": [{"uri": f"gs://{DATA}/deliveries/dlv-000002/000070/x_normal_hifi.bam", "md5": MD5}]},
        {"library_id": 1, "lims_number": "000065", "library_type": "ad-wes-tumor",
         "files": [{"uri": f"gs://{DATA}/deliveries/dlv-000003/000065/x_R{i}.fastq.gz", "md5": MD5} for i in (1, 2)]}])
    assert runner_raft.input_roots(s) == {"fastqs": f"gs://{DATA}/deliveries", "bams": f"gs://{DATA}/deliveries/dlv-000002"}
    assert runner_raft.project_id(s) == "wrk-000001" and runner_raft.raft_root(s) == f"gs://{WF}"
    with pytest.raises(ValueError):
        runner_raft.project_id(spec(workflows_uri=f"gs://{WF}/raft/qc/P105/"))


def test_watch_gives_up_on_a_silent_setup():
    class Silent(FakeProc):
        def _gen(self):
            yield "RAFT v1.5.3\n"
            while not self.killed:
                import time
                time.sleep(0.05)
                if False:
                    yield ""
    t = [0.0]

    def clock():
        t[0] += 30.0
        return t[0]
    st = runner_raft.Status(FakeGcs(), "gs://b/_run/status.json", "wrk-000001")
    p = Silent([], 0)
    out = runner_raft.watch(p, st, deadline=1e12, silence_minutes=20, clock=clock)
    assert out["result"] == "silent" and p.killed


def test_output_kinds():
    assert runner_raft.output_kind("qc/qc_report/qc_checks.tsv") == "qc.qc_report"
    assert runner_raft.output_kind("qc/IGI/P105/ar-rna-tumor/qc/x.json") == "qc.ar-rna-tumor"
    assert runner_raft.output_kind("top.txt") == "file"


# ---------------------------------------------------------------- the worker's run loop (real LIMS)

needs_lims = pytest.mark.skipif(not os.environ.get("IGI_LIMS_DIR"), reason="IGI_LIMS_DIR names no igi-lims checkout")


@pytest.fixture
def loop():
    from lims_backends import RealLims
    lims = RealLims(os.environ["IGI_LIMS_DIR"])
    env = {"gcp": {"project_id": "example-project", "region": "us-east1"},
           "buckets": {"incoming": "example-incoming", "data": DATA, "workflows": WF, "results": RES, "refs": REFS},
           "images": {"runner_raft": IMAGE},
           "batch": {"subnetwork": "projects/example-project/regions/us-east1/subnetworks/igi"}}
    gcs, batch = FakeGcs(), B.FakeBatch()
    runs = Runs(Settings.build(env), Lims(lims.send), gcs, batch)
    yield lims, runs, gcs, batch
    lims.close()


def confirmed_library(lims, reads=("SQ00001_S1_L001_R1_001.fastq.gz", "SQ00001_S1_L001_R2_001.fastq.gz")):
    """One submitted RNA-type library (cell suspension tube, single-cell GEX) whose delivery a person confirmed."""
    tube = lims.tube()
    [lid] = lims.submit([("SQ00001", tube, "ar-gex-tumor")])
    w = lambda m, p, b=None: lims.send(m, "/api" + p, b, None)
    assert w("POST", "/deliveries", {"vendor": "VND-A", "folder": "batch-1"})[0] == 201
    files = [{"incoming_path": f"batch-1/{n}", "generation": "1", "size": 100, "state": "promoted", "is_reads": True,
              "computed_md5": MD5, "vendor_md5": MD5, "manifest_path": "batch-1/md5sums.txt",
              "data_uri": f"gs://{DATA}/deliveries/dlv-000001/{n}"} for n in reads]
    assert w("PUT", "/deliveries/dlv-000001/files", {"files": files})[0] == 200
    assert w("PATCH", "/deliveries/dlv-000001", {"state": "awaiting_association"})[0] == 200
    st, body = w("PUT", "/deliveries/dlv-000001/proposals", {"proposals": [
        {"files": [f["incoming_path"] for f in files], "library_id": lid, "lims_number": tube,
         "library_type": "ar-gex-tumor", "evidence": "output_id"}]})
    assert st == 200, body
    r = lims.person.post("/deliveries/dlv-000001/confirm",
                         json={"libraries": [{"library_id": lid, "files": [f["incoming_path"] for f in files]}]})
    assert r.status_code == 200, r.get_json()
    return lid


def get(lims, path):
    return lims.send("GET", "/api" + path, None, None)[1]


def finish_runner(gcs, run, samples=None, checks=None, ok=True):
    """What the runner leaves behind for a QC run."""
    d = run["results_uri"] + "_run/"
    gcs.write_json(d + "status.json", {"schema_version": 1, "run_id": run["run_id"], "state": "succeeded" if ok else "failed",
                                       "updated": "2099-01-01T00:00:00Z",
                                       "detail": {"phase": "summarizing", "tasks_completed": 21, "tasks_cached": 19}
                                       if ok else {"code": "engine_failed", "message": "[FAILED] completed=20 failed=1"}})
    if ok:
        rep = run["results_uri"] + "qc/qc_report/"
        gcs.write_text(rep + "qc_samples.tsv", samples)
        gcs.write_text(rep + "qc_checks.tsv", checks)
        gcs.write_json(d + "outputs.json", {"schema_version": 1, "run_id": run["run_id"], "files": [
            {"uri": rep + "qc_samples.tsv", "md5": MD5, "kind": "qc.qc_report"},
            {"uri": rep + "qc_checks.tsv", "md5": MD5, "kind": "qc.qc_report"}]})


def as_gex(text):
    return text.replace("ar-rna-tumor", "ar-gex-tumor")


@needs_lims
def test_qc_is_queued_launched_followed_and_judged(loop):
    lims, runs, gcs, batch = loop
    lid = confirmed_library(lims)

    # tick 1: QC queued for the participant, launched on Batch, the library moves to qc_running
    out = runs.tick()
    assert (out.queued, out.launched) == (1, 1), out.problems
    [run] = get(lims, "/runs?state=running")["runs"]
    assert run["workflow"] == "qc" and run["input_library_ids"] == [lid] and run["batch_job_id"] == "igi-wrk-000001-1"
    assert run["results_uri"] == f"gs://{RES}/P101/qc/wrk-000001/" and run["workflows_uri"] == f"gs://{WF}/projects/wrk-000001/"
    assert get(lims, f"/participants/P101/libraries")["libraries"][0]["state"] == "qc_running"
    job = batch.jobs["igi-wrk-000001-1"]
    assert job.image == IMAGE and job.args == ["--spec", run["results_uri"] + "_run/run_spec.json"]
    assert job.env["IGI_REFS_URI"] == f"gs://{REFS}/raft" and job.env["IGI_BATCH_SUBNETWORK"].endswith("/igi")
    spec = gcs.read_json(run["results_uri"] + "_run/run_spec.json")
    contracts.validate("run_spec", spec)
    assert [f["uri"].rsplit("/", 1)[1] for f in spec["libraries"][0]["files"]] == [
        "SQ00001_S1_L001_R1_001.fastq.gz", "SQ00001_S1_L001_R2_001.fastq.gz"]

    # tick 2: nothing new is queued (QC active); progress flows to the LIMS
    gcs.write_json(run["results_uri"] + "_run/status.json", {
        "schema_version": 1, "run_id": run["run_id"], "state": "running", "updated": "2099-01-01T00:00:00Z",
        "detail": {"phase": "engine", "tasks_completed": 7, "tasks_cached": 2, "message": "[PROCESS ...] star"}})
    out = runs.tick()
    assert (out.queued, out.launched, out.progressed) == (0, 0, 1)
    p = get(lims, f"/runs/{run['run_id']}")["progress"]
    assert (p["tasks_completed"], p["tasks_cached"], p["phase"]) == (7, 2, "engine")

    # the runner finishes: verdicts posted, the library judged (coverage FAIL -> blocked), run succeeded
    finish_runner(gcs, run, as_gex((FX / "qc_samples.tsv").read_text()), as_gex((FX / "qc_checks.tsv").read_text()))
    batch.states["igi-wrk-000001-1"] = B.SUCCEEDED
    out = runs.tick()
    assert out.succeeded == 1, out.problems
    r = get(lims, f"/runs/{run['run_id']}")
    assert r["state"] == "succeeded" and r["progress"]["phase"] == "summarizing"
    lib = get(lims, "/participants/P101/libraries")["libraries"][0]
    assert lib["state"] == "blocked" and lib["qc"]["status"] == "fail" and lib["identity"]["status"] == "NA"

    # a person admits it; nothing re-queues QC (the library is no longer confirmed)
    r = lims.person.post(f"/libraries/{lid}/bypass", json={"gate": "qc_status", "reason": "2M-pair test library"})
    assert r.status_code == 200, r.get_json()
    assert get(lims, "/participants/P101/libraries")["libraries"][0]["state"] == "eligible"
    assert runs.tick().queued == 0


@needs_lims
def test_a_failed_qc_run_returns_its_libraries_and_opens_a_task(loop):
    lims, runs, gcs, batch = loop
    lid = confirmed_library(lims)
    runs.tick()
    [run] = get(lims, "/runs?state=running")["runs"]
    finish_runner(gcs, run, ok=False)
    batch.states[run["batch_job_id"]] = B.FAILED
    out = runs.tick()
    assert out.failed == 1
    r = get(lims, f"/runs/{run['run_id']}")
    assert r["state"] == "failed" and r["detail_code"] == "engine_failed"
    assert get(lims, "/participants/P101/libraries")["libraries"][0]["state"] == "confirmed"
    assert [t["kind"] for t in get(lims, "/tasks?state=open")["tasks"]] == ["run_failed"]
    # the same inputs are never relaunched automatically
    out = runs.tick()
    assert (out.queued, out.launched) == (0, 0)


@needs_lims
def test_a_person_launches_a_workflow_and_pause_holds_automatic_runs(loop):
    lims, runs, gcs, batch = loop
    lid = confirmed_library(lims)
    lims.person.post("/automation/pause", json={"reason": "test"})
    out = runs.tick()
    assert (out.queued, out.launched) == (1, 0)              # queued, held by the pause
    lims.person.post("/automation/resume", json={"reason": "test"})
    assert runs.tick().launched == 1
    [run] = get(lims, "/runs?state=running")["runs"]
    finish_runner(gcs, run, as_gex((FX / "qc_samples.tsv").read_text()), as_gex((FX / "qc_checks.tsv").read_text()))
    batch.states[run["batch_job_id"]] = B.SUCCEEDED
    runs.tick()
    lims.person.post(f"/libraries/{lid}/bypass", json={"gate": "qc_status", "reason": "test"})
    r = lims.person.post("/runs/launch", json={"participant": "P101", "workflow": "lens", "reason_code": "R006"})
    assert r.status_code == 200, r.get_json()
    assert runs.tick().launched == 1
    r2 = get(lims, f"/runs/{r.get_json()['run_id']}")
    assert r2["state"] == "running" and batch.jobs[r2["batch_job_id"]].labels["igi-workflow"] == "lens"
    assert get(lims, "/participants/P101/libraries")["libraries"][0]["state"] == "eligible"   # not moved by non-QC runs


@needs_lims
def test_a_retry_resumes_in_the_project_of_the_run_it_supersedes(loop, monkeypatch):
    lims, runs, gcs, batch = loop
    first = {"run_id": "wrk-000003", "workflows_uri": f"gs://{WF}/projects/wrk-000003/"}
    monkeypatch.setattr(runs.lims, "runs", lambda **kw: [first, {"run_id": "wrk-000002", "workflows_uri": None}])
    retry = {"run_id": "wrk-000007", "workflow": "qc", "participant": "P101", "supersedes": "wrk-000003"}
    assert runs.uris(retry) == (f"gs://{WF}/projects/wrk-000003/", f"gs://{RES}/P101/qc/wrk-000007/")
    # a superseded run from before projects were named by run (or unknown) gets the retry's own project
    first["workflows_uri"] = f"gs://{WF}/raft/qc/P101/"
    assert runs.uris(retry)[0] == f"gs://{WF}/projects/wrk-000007/"
    assert runs.uris({**retry, "supersedes": None})[0] == f"gs://{WF}/projects/wrk-000007/"


@needs_lims
def test_a_retry_resumes_in_the_project_of_the_attempt_before_unless_fresh(loop, monkeypatch):
    # the LIMS's retry keeps the first attempt's supersedes (often none): the attempt chain is the idempotency key
    lims, runs, gcs, batch = loop
    earlier = [{"run_id": "wrk-000007", "idempotency_key": "k1", "attempt": 1, "workflows_uri": f"gs://{WF}/projects/wrk-000007/"},
               {"run_id": "wrk-000005", "idempotency_key": "k0", "attempt": 1, "workflows_uri": f"gs://{WF}/projects/wrk-000005/"}]
    monkeypatch.setattr(runs.lims, "runs", lambda **kw: earlier)
    retry = {"run_id": "wrk-000008", "workflow": "qc", "participant": "P101", "idempotency_key": "k1", "attempt": 2,
             "supersedes": None}
    assert runs.uris(retry)[0] == f"gs://{WF}/projects/wrk-000007/"
    # from scratch: its own project
    assert runs.uris({**retry, "fresh": True})[0] == f"gs://{WF}/projects/wrk-000008/"
    # attempt 3 resumes attempt 2, wherever that ran (here: from scratch, in its own project)
    earlier.append({"run_id": "wrk-000008", "idempotency_key": "k1", "attempt": 2, "workflows_uri": f"gs://{WF}/projects/wrk-000008/"})
    assert runs.uris({**retry, "run_id": "wrk-000009", "attempt": 3})[0] == f"gs://{WF}/projects/wrk-000008/"
    # a first attempt with the same key (a fresh launch) gets its own project
    assert runs.uris({**retry, "attempt": 1})[0] == f"gs://{WF}/projects/wrk-000008/"


# ---------------------------------------------------------------- rule workflows start by themselves

class _PlansLims:
    def __init__(self, plans, paused=False):
        self._plans, self.paused, self.created, self.tasks = plans, paused, [], []

    def automation_state(self):
        return {"paused": self.paused}

    def plans(self):
        return self._plans

    def create_run(self, body):
        from igi_automaton.worker.lims import Conflict
        if any(b["idempotency_key"] == body["idempotency_key"] for b in self.created):
            raise Conflict(409, {"error": "exists"}, "create run")
        self.created.append(body)
        return {"run_id": f"wrk-{len(self.created):06d}"}

    def open_task(self, kind, subject, key, roles):
        self.tasks.append((kind, subject, key, roles))
        return {"task_id": "tsk-000001"}


def _plan(**over):
    p = {"participant": "P105", "group": "T0", "workflow": "lens", "ready": True, "waiting": [], "why": None,
         "input_library_ids": [9, 1, 3], "bypass_ids": [], "eligible_set_changed_at": "2000-01-01T00:00:00Z",
         "last_run": None}
    p.update(over)
    return p


def test_ready_plans_of_auto_workflows_are_queued_per_group():
    from igi_automaton.worker.runs import Summary, now
    s = Settings.build({"buckets": {}}, None)
    plans = [_plan(), _plan(group="T1", input_library_ids=[4, 3, 10], last_run="wrk-000002"),
             _plan(workflow="immunonx"),                                           # auto: false
             _plan(group="T2", ready=False, waiting=["hla_alleles"], why="no HLA alleles recorded"),
             _plan(group="T3", ready=False, waiting=["libraries", "hla_alleles"]),
             _plan(group="T4", eligible_set_changed_at=now())]                    # inside the quiet period
    lims = _PlansLims(plans)
    out = Summary()
    Runs(s, lims, None, None).queue_due(out)
    assert out.queued == 2 and [b["params"]["group"] for b in lims.created] == ["T0", "T1"]
    first, second = lims.created
    assert first["input_library_ids"] == [1, 3, 9] and first["supersedes"] is None and second["supersedes"] == "wrk-000002"
    assert first["idempotency_key"] != second["idempotency_key"]
    assert lims.tasks == [("hla_alleles_needed", {"type": "participant", "id": "P105"}, "hla_alleles_needed:p105",
                           ["confirmers"])]
    Runs(s, lims, None, None).queue_due(out)                                     # the same sets do not run twice
    assert len(lims.created) == 2
    paused = _PlansLims(plans, paused=True)
    Runs(s, paused, None, None).queue_due(Summary())
    assert paused.created == [] and paused.tasks == []


def test_the_group_reaches_the_manifest():
    from igi_automaton import raft_manifest as rm
    spec = json.loads((contracts.CONTRACTS / "examples" / "run_spec" / "lens_p105.json").read_text())
    for lib in spec["libraries"]:
        if len(lib["files"]) == 1:
            lib["files"].append({"uri": lib["files"][0]["uri"].replace("_R1", "_R2"), "md5": MD5})
    assert {ln.split("\t")[6] for ln in rm.build(spec).splitlines()[1:]} == {"T0"}
    spec["group"] = "T1"
    contracts.validate("run_spec", spec)
    assert {ln.split("\t")[6] for ln in rm.build(spec).splitlines()[1:]} == {"T1"}
