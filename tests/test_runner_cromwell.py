"""WP11: the Cromwell runner around a fake Cromwell: inputs from the template and the spec, the Batch settings,
following Cromwell's log, publishing outputs, keeping the call-cache database between attempts."""
from __future__ import annotations

import json

import pytest

from igi_automaton import contracts, runner_cromwell as C
from igi_automaton.gcs import FakeGcs

DATA, WF, RES, REFS = "example-data", "example-workflows", "example-results", "example-refs"
MD5 = "0" * 32
TEMPLATE = {
    "immuno.tumor_sequence": [{"sequence": {"fastq1": "TUMOR_DNA_R1_PATH", "fastq2": "TUMOR_DNA_R2_PATH"},
                               "readgroup": "@RG\tID:Tumor_DNA\tSM:TumorDNA-SAMPLE-NAME"}],
    "immuno.tumor_sample_name": "TumorDNA-SAMPLE-NAME",
    "immuno.normal_sequence": [{"sequence": {"fastq1": "NORMAL_DNA_R1_PATH", "fastq2": "NORMAL_DNA_R2_PATH"},
                                "readgroup": "@RG\tID:Normal_DNA\tSM:NormalDNA-SAMPLE-NAME"}],
    "immuno.normal_sample_name": "NormalDNA-SAMPLE-NAME",
    "immuno.rna_sequence": [{"sequence": {"fastq1": "TUMOR_RNA_R1_PATH", "fastq2": "TUMOR_RNA_R2_PATH"},
                             "readgroup": "ID:Tumor_RNA\tSM:TumorRNA-SAMPLE-NAME"}],
    "immuno.sample_name": "TumorRNA-SAMPLE-NAME",
    "immuno.reference": "gs://example-upstream/human_GRCh38_ens105/aligner_indices/all_sequences.fa",
    "immuno.per_target_intervals": [{"file": "gs://example-upstream/human_GRCh38_ens105/x.interval_list", "label": "x"}],
    "immuno.prediction_algorithms": ["all"],
    "immuno.strand": "second",
    "percentile_threshold": 1,
}


def lib(lid, typ, sq, stem):
    return {"library_id": lid, "lims_number": "0000%02d" % lid, "library_type": typ, "output_id": sq,
            "files": [{"uri": f"gs://{DATA}/deliveries/dlv-000001/{stem}_R{i}.fastq.gz", "md5": MD5} for i in (1, 2)]}


def spec(**over):
    s = {"schema_version": 1, "run_id": "wrk-000020", "attempt": 1, "workflow": "immunonx", "version": "1.6.0",
         "runner": "cromwell", "participant": "P105", "idempotency_key": "c" * 64,
         "libraries": [lib(1, "ad-wes-tumor", "SQ00001", "tumor_wes"), lib(3, "nd-wes-normal", "SQ00003", "normal_wes"),
                       lib(9, "ar-rna-tumor", "SQ00009", "full_rna")],
         "workflows_uri": f"gs://{WF}/projects/wrk-000020/", "results_uri": f"gs://{RES}/P105/immunonx/wrk-000020/",
         "params": {}, "bypasses": [],
         "hla_alleles": ["HLA-A*02:01", "HLA-A*24:02", "HLA-B*07:02", "HLA-B*44:02", "HLA-C*05:01", "HLA-C*07:02"],
         "hla_class_ii_alleles": ["HLA-DRB1*15:01", "HLA-DQB1*06:02"]}
    s.update(over)
    return s


ENV = {"IGI_GCP_PROJECT": "example-project", "IGI_GCP_REGION": "us-east1", "IGI_REFS_URI": f"gs://{REFS}/immunonx",
       "IGI_BATCH_NETWORK": "projects/example-project/global/networks/lab", "IGI_BATCH_ZONES": "us-east1-b us-east1-c",
       "IGI_CLOUD_SDK_IMAGE": "us-east1-docker.pkg.dev/example-project/igi/cromwell-cloud-sdk@sha256:" + "a" * 64,
       "IGI_BATCH_SUBNETWORK": "projects/example-project/regions/us-east1/subnetworks/lab",
       "IGI_BATCH_PRIVATE": "1", "IGI_BATCH_SPOT": "1",
       "IGI_RUNNER_IMAGE": "us-east1-docker.pkg.dev/example/igi/runner-cromwell@sha256:" + "d" * 64}


def test_the_spec_validates():
    contracts.validate("run_spec", spec())


def test_inputs_fill_the_template():
    inp = C.inputs(spec(), TEMPLATE, f"gs://{REFS}/immunonx/")
    assert inp["immuno.reference"] == f"gs://{REFS}/immunonx/human_GRCh38_ens105/aligner_indices/all_sequences.fa"
    assert inp["immuno.per_target_intervals"][0]["file"] == f"gs://{REFS}/immunonx/human_GRCh38_ens105/x.interval_list"
    t = inp["immuno.tumor_sequence"][0]
    assert t["sequence"] == {"fastq1": f"gs://{DATA}/deliveries/dlv-000001/tumor_wes_R1.fastq.gz",
                             "fastq2": f"gs://{DATA}/deliveries/dlv-000001/tumor_wes_R2.fastq.gz"}
    assert t["readgroup"] == "@RG\tID:P105-tumor-dna-SQ00001\tPU:SQ00001\tSM:P105-tumor-dna\tLB:lib-000001\tPL:Illumina\tCN:IGI"
    assert inp["immuno.rna_sequence"][0]["readgroup"].startswith("ID:P105-tumor-rna-SQ00009\t")    # the template's form
    assert (inp["immuno.tumor_sample_name"], inp["immuno.normal_sample_name"], inp["immuno.sample_name"]) == (
        "P105-tumor-dna", "P105-normal-dna", "P105-tumor-rna")
    assert inp["immuno.clinical_mhc_classI_alleles"][0] == "HLA-A*02:01"
    assert inp["immuno.clinical_mhc_classII_alleles"] == ["DRB1*15:01", "DQB1*06:02"]
    assert inp["immuno.strand"] == "second" and C.placeholders(inp) == [] and "percentile_threshold" not in inp
    assert TEMPLATE["immuno.reference"].startswith("gs://example-upstream/")             # the template is not changed
    bare = C.inputs(spec(hla_alleles=None, hla_class_ii_alleles=None), TEMPLATE, f"gs://{REFS}/immunonx")
    assert "immuno.clinical_mhc_classI_alleles" not in bare and "immuno.clinical_mhc_classII_alleles" not in bare
    assert C.placeholders(TEMPLATE) == ["immuno.tumor_sequence", "immuno.tumor_sample_name", "immuno.normal_sequence",
                                        "immuno.normal_sample_name", "immuno.rna_sequence", "immuno.sample_name"]


def test_inputs_need_one_library_of_each_role():
    s = spec()
    with pytest.raises(ValueError, match="no normal dna library"):
        C.inputs(dict(s, libraries=[s["libraries"][0], s["libraries"][2]]), TEMPLATE, "gs://r/")
    with pytest.raises(ValueError, match="more than one tumor dna"):
        C.inputs(dict(s, libraries=s["libraries"] + [lib(2, "ad-wgs-tumor", "SQ00002", "tumor_wgs")]), TEMPLATE, "gs://r/")
    one = lib(1, "ad-wes-tumor", "SQ00001", "x")
    one["files"] = one["files"][:1]
    with pytest.raises(ValueError, match="one R1 and one R2"):
        C.inputs(dict(s, libraries=[one] + s["libraries"][1:]), TEMPLATE, "gs://r/")


def test_cromwell_settings(tmp_path):
    conf = C.cromwell_conf(spec(), ENV, tmp_path / "db")
    assert 'actor-factory = "cromwell.backend.google.batch.GcpBatchBackendLifecycleActorFactory"' in conf
    assert f'root = "gs://{WF}/projects/wrk-000020/cromwell-executions"' in conf
    assert 'location = "us-east1"' in conf and 'compute-service-account' not in conf
    assert 'network-name = "projects/example-project/global/networks/lab"' in conf
    assert 'subnetwork-name = "projects/example-project/regions/us-east1/subnetworks/lab"' in conf
    assert f"jdbc:hsqldb:file:{tmp_path / 'db'}/cromwell;" in conf
    assert f'cloud-sdk-image-url = "{ENV["IGI_CLOUD_SDK_IMAGE"]}"' in conf      # Cromwell's own default is gone
    with pytest.raises(ValueError, match="images.cloud_sdk"):
        C.cromwell_conf(spec(), {k: v for k, v in ENV.items() if k != "IGI_CLOUD_SDK_IMAGE"}, tmp_path)
    assert "compute-service-account = \"sa@x\"" in C.cromwell_conf(spec(), dict(ENV, IGI_BATCH_SERVICE_ACCOUNT="sa@x"), tmp_path)
    opts = C.workflow_options(spec(), ENV)
    assert opts["default_runtime_attributes"] == {"preemptible": 1, "maxRetries": 2, "noAddress": True,
                                                  "zones": "us-east1-b us-east1-c"}
    with pytest.raises(ValueError, match="batch.zones"):             # Cromwell would ask for us-central1-b
        C.workflow_options(spec(), {k: v for k, v in ENV.items() if k != "IGI_BATCH_ZONES"})
    with pytest.raises(ValueError, match="outside us-east1"):
        C.workflow_options(spec(), dict(ENV, IGI_BATCH_ZONES="us-east1-b us-central1-b"))
    assert opts["google_labels"]["igi-run"] == "wrk-000020"
    assert C.workflow_options(spec(), dict(ENV, IGI_BATCH_SPOT="0"))["default_runtime_attributes"]["preemptible"] == 0


def test_jobs_follow_cromwells_log():
    j = C.Jobs()
    for line in [
        "[2026-12-15 10:00:01,00] [info] GcpBatchAsyncBackendJobExecutionActor [UUID(1f2bd1a2)immuno.somaticExome.mutect:3:1]: Status change from - to Running",
        "[2026-12-15 10:20:01,00] [info] GcpBatchAsyncBackendJobExecutionActor [UUID(1f2bd1a2)immuno.somaticExome.mutect:3:1]: Status change from Running to Succeeded",
        "[2026-12-15 10:00:02,00] [info] GcpBatchAsyncBackendJobExecutionActor [UUID(1f2bd1a2)immuno.rna.star:NA:1]: Status change from - to Running",
        "[2026-12-15 10:00:03,00] [info] BackendCacheHitCopyingActor [UUID(1f2bd1a2)immuno.hla.optitype:NA:1]: Call cache hit process had 0 total hit failures before completing successfully",
        "unrelated line"]:
        j.read(line)
    assert j.counts() == {"tasks_completed": 2, "tasks_cached": 1, "tasks_total": None}
    rows, counts = j.live()
    assert rows[0] == {"name": "immuno.somaticExome.mutect:3:1", "status": "Succeeded"} and counts == {
        "Succeeded": 1, "Running": 1, "CACHED": 1}


def test_output_files_walk_arrays_and_structs():
    outs = {"immuno.final_tsv": "gs://x/a.tsv", "immuno.pvacseq": {"mhc_i": ["gs://x/b.tsv", "gs://x/c.tsv"], "n": 3},
            "immuno.none": None, "immuno.count": 4}
    assert C.output_files(outs) == [("final_tsv", "gs://x/a.tsv"), ("pvacseq", "gs://x/b.tsv"), ("pvacseq", "gs://x/c.tsv")]


class FakeCromwell:
    def __init__(self, lines, work, meta, code=0):
        self.lines, self.work, self.meta, self.code = lines, work, meta, code
        self.returncode = None
        self.stdout = self._gen()

    def _gen(self):
        for l in self.lines:
            yield l + "\n"
        if self.meta is not None:
            (self.work / "metadata.json").write_text(json.dumps(self.meta))
        (self.work / "cromwell-db").mkdir(exist_ok=True)
        (self.work / "cromwell-db" / "cromwell.script").write_text("db")
        self.returncode = self.code

    def poll(self):
        return self.returncode

    def wait(self):
        return self.code

    def terminate(self):
        self.returncode = -15


def world(tmp_path, monkeypatch, meta, code=0):
    root = tmp_path / "wdl"
    (root / "example_data").mkdir(parents=True)
    (root / "example_data" / "immuno_gcp.yml").write_text(json.dumps(TEMPLATE))        # JSON is YAML
    monkeypatch.setattr(C, "WDL_ROOT", root)
    gcs = FakeGcs()
    s = spec()
    spec_uri = s["results_uri"] + "_run/run_spec.json"
    gcs.write_json(spec_uri, s)
    calls = []
    work = tmp_path / "work"

    def popen(cmd, **kw):
        calls.append(cmd)
        return FakeCromwell(["Cromwell starting", "[UUID(1f2bd1a2)immuno.x:NA:1]: Status change from Running to Succeeded"],
                            work, meta, code)
    return gcs, s, spec_uri, popen, work, calls


def test_a_run_publishes_outputs_and_keeps_its_database(tmp_path, monkeypatch):
    out = f"gs://{WF}/projects/wrk-000020/cromwell-executions/immuno/abc/call-pvacseq/"
    meta = {"status": "Succeeded", "outputs": {
        "immuno.pvacseq_mhc_i": [out + "P105-tumor-dna.all_epitopes.tsv"], "immuno.final_tsv": out + "variants.final.tsv"}}
    gcs, s, spec_uri, popen, work, calls = world(tmp_path, monkeypatch, meta)
    for u in (out + "P105-tumor-dna.all_epitopes.tsv", out + "variants.final.tsv"):
        gcs.objects[u] = b"x"
    assert C.run(spec_uri, gcs=gcs, env=ENV, popen=popen, work=work) == 0
    cmd = calls[0]
    assert cmd[:2] == ["java", "-Xmx6g"] and "run" in cmd and cmd[cmd.index("--imports") + 1] == str(C.WDL_IMPORTS)
    assert cmd[cmd.index("run") + 1].endswith("definitions/immuno.wdl")
    inp = json.loads((work / "inputs.json").read_text())
    assert inp["immuno.reference"].startswith(f"gs://{REFS}/immunonx/human_GRCh38_ens105/")
    assert gcs.read_json(s["results_uri"] + "_run/cromwell_inputs.json") == inp
    st = gcs.read_json(s["results_uri"] + "_run/status.json")
    assert st["state"] == "succeeded" and st["detail"]["tasks_completed"] == 1
    files = gcs.read_json(s["results_uri"] + "_run/outputs.json")["files"]
    contracts.validate("run_outputs", gcs.read_json(s["results_uri"] + "_run/outputs.json"))
    by = {f["uri"]: f for f in files}
    epi = s["results_uri"] + "pvacseq_mhc_i/P105-tumor-dna.all_epitopes.tsv"
    assert by[epi]["library_id"] == 1 and by[epi]["kind"] == "immunonx.pvacseq_mhc_i"
    assert "library_id" not in by[s["results_uri"] + "final_tsv/variants.final.tsv"]
    contracts.validate("run_versions", gcs.read_json(s["results_uri"] + "_run/versions.json"))
    contracts.validate("run_live", gcs.read_json(s["results_uri"] + "_run/live.json"))
    assert gcs.read_bytes(s["workflows_uri"] + "cromwell-db.tgz")
    assert "Status change" in gcs.read_text(s["results_uri"] + "_run/logs/cromwell-console.log")

    # the next attempt restores the database, so Cromwell's call cache reuses the finished calls
    work2 = tmp_path / "work2"
    assert C.restore_db(gcs, s["workflows_uri"] + "cromwell-db.tgz", work2 / "cromwell-db")
    assert (work2 / "cromwell-db" / "cromwell.script").read_text() == "db"


def test_a_failed_workflow_reports_cromwells_failure(tmp_path, monkeypatch):
    meta = {"status": "Failed", "failures": [{"message": "Task immuno.mutect:1:1 failed. Job exit code 1"}]}
    gcs, s, spec_uri, popen, work, calls = world(tmp_path, monkeypatch, meta, code=1)
    assert C.run(spec_uri, gcs=gcs, env=ENV, popen=popen, work=work) == 1
    st = gcs.read_json(s["results_uri"] + "_run/status.json")
    assert st["state"] == "failed" and st["detail"]["code"] == "engine_failed"
    assert st["detail"]["message"].startswith("Task immuno.mutect:1:1 failed")
    assert gcs.read_bytes(s["workflows_uri"] + "cromwell-db.tgz")            # kept for the retry


def test_a_spec_without_the_libraries_fails_before_cromwell(tmp_path, monkeypatch):
    gcs, s, spec_uri, popen, work, calls = world(tmp_path, monkeypatch, {"status": "Succeeded"})
    gcs.write_json(spec_uri, dict(s, libraries=s["libraries"][:1]))
    assert C.run(spec_uri, gcs=gcs, env=ENV, popen=popen, work=work) == 1
    assert calls == []
    st = gcs.read_json(s["results_uri"] + "_run/status.json")
    assert st["detail"]["code"] == "inputs_invalid" and "no normal dna or tumor rna library" in st["detail"]["message"]


def test_the_worker_starts_a_cromwell_head_job():
    from igi_automaton.worker import batch as B
    from igi_automaton.worker.runs import Runs
    from igi_automaton.worker.settings import Settings
    image = "us-east1-docker.pkg.dev/example/igi/runner-cromwell@sha256:" + "e" * 64
    env = {"gcp": {"project_id": "example-project", "region": "us-east1"},
           "buckets": {"incoming": "example-incoming", "data": DATA, "workflows": WF, "results": RES, "refs": REFS},
           "images": {"runner_cromwell": image},
           "batch": {"subnetwork": "projects/example-project/regions/us-east1/subnetworks/igi",
                     "zones": ["us-east1-b", "us-east1-c", "us-east1-d"]}}
    runs = Runs(Settings.build(env), None, FakeGcs(), B.FakeBatch())
    job = runs.head_job({"run_id": "wrk-000020", "attempt": 1, "workflow": "immunonx", "runner": "cromwell"},
                        f"gs://{RES}/P105/immunonx/wrk-000020/_run/run_spec.json")
    assert job.image == image and job.args == ["--spec", f"gs://{RES}/P105/immunonx/wrk-000020/_run/run_spec.json"]
    assert job.env["IGI_REFS_URI"] == f"gs://{REFS}/immunonx" and job.env["IGI_RUN_HOURS"] == "120"
    assert job.machine_type == "e2-standard-4" and job.max_run_hours == 122
    assert (job.cpu_milli, job.memory_mib, job.env["IGI_CROMWELL_HEAP_GB"]) == (3500, 14336, "12")
    assert job.env["IGI_BATCH_ZONES"] == "us-east1-b us-east1-c us-east1-d"
    assert "IGI_CLOUD_SDK_IMAGE" not in job.env                               # not set in this environment


def test_a_topup_is_another_read_group_of_the_same_sample():
    top = dict(lib(12, "ad-wes-tumor", "SQ00012", "tumor_wes_topup"), topup_of=1)
    s = spec(libraries=spec()["libraries"] + [top])
    contracts.validate("run_spec", s)
    inp = C.inputs(s, TEMPLATE, f"gs://{REFS}/immunonx/")
    t = inp["immuno.tumor_sequence"]
    assert [x["readgroup"].split("\t")[1] for x in t] == ["ID:P105-tumor-dna-SQ00001", "ID:P105-tumor-dna-SQ00012"]
    assert {x["readgroup"].split("\t")[4] for x in t} == {"LB:lib-000001"}        # one library, one sample
    assert {x["readgroup"].split("\t")[3] for x in t} == {"SM:P105-tumor-dna"}
    other = dict(lib(12, "ad-wes-tumor", "SQ00012", "tumor_wes_topup"))            # not a top-up: another library
    with pytest.raises(ValueError, match="more than one tumor dna"):
        C.inputs(spec(libraries=spec()["libraries"] + [other]), TEMPLATE, "gs://r/")
