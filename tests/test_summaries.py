"""Run summaries (build spec, Results): the ImmunoNX summarizer on small synthetic outputs, the contract's
RunSummary shape, and the worker's summarize step (against the real LIMS when IGI_LIMS_DIR names a checkout)."""
from __future__ import annotations

import gzip
import os
from pathlib import Path

import pytest
import yaml
from jsonschema import Draft202012Validator

from igi_automaton import summaries
from igi_automaton.gcs import FakeGcs
from igi_automaton.summaries import Files, immunonx
from igi_automaton.worker.lims import Lims, LimsError
from igi_automaton.worker.runs import Runs, Summary
from igi_automaton.worker.settings import Settings

OPENAPI = Path(__file__).resolve().parents[1] / "contracts" / "openapi" / "lims-automation.yaml"
PRE = "gs://example-results/P101/immunonx/wrk-000007/"


def validate_summary(body: dict) -> None:
    components = yaml.safe_load(OPENAPI.read_text())["components"]
    schema = {"$ref": "#/components/schemas/RunSummary", "components": components}
    errors = sorted(Draft202012Validator(schema).iter_errors(body), key=str)
    assert not errors, [e.message for e in errors[:5]]


def vcf(filters: list[str]) -> bytes:
    rows = "".join(f"chr1\t{100 + i}\t.\tA\tT\t.\t{f}\t.\n" for i, f in enumerate(filters))
    return gzip.compress(("##fileformat=VCFv4.2\n#CHROM\tPOS\tID\tREF\tALT\tQUAL\tFILTER\tINFO\n" + rows).encode())


def tsv(header: list[str], rows: list[list]) -> bytes:
    return ("\n".join(["\t".join(header)] + ["\t".join(str(v) for v in r) for r in rows]) + "\n").encode()


def picard(cols: dict) -> bytes:
    return ("## htsjdk.samtools.metrics.StringHeader\n\n## METRICS CLASS\tx\n" + "\t".join(cols) + "\n"
            + "\t".join(str(v) for v in cols.values()) + "\n\n").encode()


FLAGSTAT = (b"1000 + 0 in total (QC-passed reads + QC-failed reads)\n0 + 0 secondary\n10 + 0 supplementary\n"
            b"50 + 0 duplicates\n990 + 0 mapped (99.00% : N/A)\n")
NEO = ["ID", "Gene", "AA Change", "Best Peptide", "Allele", "IC50 MT", "IC50 WT", "%ile MT", "RNA Expr", "RNA VAF",
       "DNA VAF", "Tier"]


def outputs() -> dict[str, bytes]:
    """A synthetic participant's ImmunoNX outputs, cut down to what the summarizer reads."""
    return {
        "hla_typing/clinical_calls.txt": b"HLA-A*02:01,HLA-A*03:01,HLA-B*07:02,HLA-B*08:01,HLA-C*07:01,HLA-C*07:02,",
        "hla_typing/consensus_calls.txt": b",HLA-A*02:01,HLA-A*03:01,HLA-B*07:02,HLA-B*08:01,HLA-C*07:01,HLA-C*07:02,"
                                          b"DRB1*15:01,DQB1*06:02",
        "hla_typing/optitype_normal_result.tsv": tsv(["", "A1", "A2", "B1", "B2", "C1", "C2", "Reads", "Objective"],
                                                     [[0, "A*02:01", "A*03:01", "B*07:02", "B*08:01", "C*07:01",
                                                       "C*07:02", 900, 880]]),
        "hla_typing/optitype_tumor_result.tsv": tsv(["", "A1", "A2", "B1", "B2", "C1", "C2", "Reads", "Objective"],
                                                    [[0, "A*02:01", "A*03:01", "B*07:02", "B*08:01", "C*07:01",
                                                      "C*07:02", 700, 690]]),
        "qc/concordance.somalier.pairs.tsv": tsv(["#sample_a", "sample_b", "relatedness", "hom_concordance", "n"],
                                                 [["P101-normal-dna", "P101-tumor-dna", "0.962", "0.99", 20000]]),
        "qc/tumor.bam.flagstat": FLAGSTAT, "qc/normal.bam.flagstat": FLAGSTAT, "qc/MarkedSorted.bam.flagstat": FLAGSTAT,
        "qc/tumor.roi-HsMetrics.txt": picard({"MEAN_TARGET_COVERAGE": "150.25", "PCT_TARGET_BASES_30X": "0.95",
                                              "PCT_TARGET_BASES_100X": "0.7"}),
        "qc/normal.roi-HsMetrics.txt": picard({"MEAN_TARGET_COVERAGE": "80.5", "PCT_TARGET_BASES_30X": "0.9",
                                               "PCT_TARGET_BASES_100X": "0.3"}),
        "qc/tumor.VerifyBamId.selfSM": tsv(["#SEQ_ID", "FREEMIX"], [["P101-tumor-dna", "0.041"]]),
        "qc/normal.VerifyBamId.selfSM": tsv(["#SEQ_ID", "FREEMIX"], [["P101-normal-dna", "0.001"]]),
        "qc/rna_metrics.txt": picard({"PCT_MRNA_BASES": "0.9"}),
        "qc/trimmed_read_1strandness_check.txt": b"checking strandedness\nData is likely RF/fr-firststrand\n",
        "somatic/mutect_filtered.vcf.gz": vcf(["PASS", "PASS", "weak_evidence"]),
        "somatic/strelka_filtered.vcf.gz": vcf(["PASS"]),
        "somatic/varscan_filtered.vcf.gz": vcf(["PASS", "PASS"]),
        "somatic/annotated_filtered.vcf.gz": vcf(["PASS", "PASS", "SOMATIC_LLR"]),
        "somatic/somaticSV.vcf.gz": vcf(["PASS", "MinSomaticScore"]),
        "variants_final_annotated_tsv/variants.final.annotated.tsv": tsv(
            ["CHROM", "POS", "REF", "ALT", "set", "P101-normal-dna.AF", "P101-tumor-dna.AF", "P101-tumor-dna.DP",
             "Consequence", "SYMBOL", "HGVSp"],
            [["chr1", 100, "A", "T", "Intersection", "0.0", "0.25", "120", "missense_variant", "GENEA", "ENSP1:p.Glu2Val"],
             ["chr2", 200, "C", "G", "mutect-strelka", "0.0", "0.5", "80", "stop_gained", "GENEB", "ENSP2:p.Ser3Ter"]]),
        "rnaseq/star-fusion.fusion_predictions.abridged.tsv": tsv(
            ["#FusionName", "JunctionReadCount", "SpanningFragCount", "SpliceType", "LeftBreakpoint", "RightBreakpoint",
             "FFPM", "annots"],
            [["GENEC--GENED", "12", "3", "ONLY_REF_SPLICE", "chr3:10:+", "chr4:20:-", "0.31",
              '["INTERCHROMOSOMAL[chr3--chr4]"]']]),
        "rnaseq/finspector.FusionInspector.fusions.abridged.tsv": tsv(["#FusionName"], [["GENEC--GENED"]]),
        "rnaseq/finspector.fusion_inspector_web.html": b"<html></html>",
        "pVACseq/P101-tumor-dna.Combined.all_epitopes.aggregated.tsv": tsv(NEO, [
            ["v1", "GENEA", "E2V", "KLMNPQRSV", "A*02:01", "20.5", "300", "0.1", "12.3", "0.4", "0.25", "Pass"],
            ["v2", "GENEB", "S3*", "AAAAAAAAA", "B*07:02", "900", "900", "5", "0", "0", "0.5", "NoExpr"]]),
        "pVACseq/app.R": b"# pVACview\n",
        "pVACfuse/P101-tumor-dna.Combined.all_epitopes.aggregated.tsv": tsv(
            ["ID", "Gene", "Best Peptide", "Allele", "IC50 MT", "%ile MT", "Expr", "Read Support", "Tier"],
            [["f1", "GENEC_GENED", "PEPTIDEAA", "A*02:01", "30", "1", "0.3", "15.000", "Pass"],
             ["f2", "GENEC_GENED", "PEPTIDEAA", "A*02:01", "30", "1", "0.3", "15.000", "Pass"]]),
        "tumor_cram/tumor.cram": b"",
    }


def files_of(objs: dict[str, bytes], prefix: str = PRE) -> Files:
    return Files(prefix, [{"uri": prefix + rel, "size": len(b)} for rel, b in objs.items()],
                 lambda uri: objs.get(uri[len(prefix):]))


def by_title(s: dict) -> dict:
    return {sec["title"]: sec for sec in s["sections"]}


def facts(sec: dict) -> dict:
    return {f["label"]: f for f in sec.get("facts", [])}


def test_immunonx_summary_reads_each_tool_and_fits_the_contract():
    s = immunonx.summarize({"run_id": "wrk-000007"}, files_of(outputs()))
    validate_summary(s)
    assert s["summarizer"] == immunonx.NAME and s["status"] == "partial"      # no pVACsplice table
    assert s["problems"] == ["pVACsplice: no aggregated candidate table"]
    head = {h["label"]: h for h in s["headline"]}
    assert head["Same person (Somalier)"] == {"label": "Same person (Somalier)", "value": 0.962, "hint": "ok"}
    assert head["Contamination (highest FREEMIX)"]["value"] == 0.041
    assert head["Contamination (highest FREEMIX)"]["hint"] == "warn"
    assert head["HLA class I"]["value"] == "matches the typing"
    assert head["Somatic variants"]["value"] == 2 and head["Fusions (STAR-Fusion)"]["value"] == 1
    assert head["Neoantigen candidates (pVACseq)"]["value"] == "1 Pass of 2"
    sec = by_title(s)
    hla = sec["HLA"]["tables"][0]
    assert [r[0] for r in hla["rows"]] == ["A", "B", "C", "DRB1", "DQB1"]
    assert hla["rows"][3] == ["DRB1", None, "DRB1*15:01", None, None]
    qc = sec["Sequencing QC"]["tables"][0]
    assert qc["rows"][0][:8] == ["Tumor DNA", 990, 99.0, 5.0, 150.2, 95.0, 70.0, 0.041]
    assert qc["row_hints"] == ["warn", None, None] and qc["rows"][2][-2:] == [90.0, "RF/fr-firststrand"]
    som = facts(sec["Somatic variants"])
    assert som["Mutect2 (PASS)"]["value"] == 2 and som["Combined and filtered (PASS)"]["value"] == 2
    assert som["Structural variants (Manta) (PASS)"]["value"] == 1
    assert sec["Somatic variants"]["tables"][0]["rows"][0][:3] == ["GENEB", "stop gained", "p.Ser3Ter"]
    fus = sec["Fusions"]["tables"][0]["rows"][0]
    assert fus[:4] == ["GENEC--GENED", 12, 3, 0.31] and fus[-1] == "INTERCHROMOSOMAL[chr3--chr4]"
    neo = sec["Neoantigens from somatic variants (pVACseq)"]
    assert neo["tables"][0]["rows"] == [["GENEA", "E2V", "KLMNPQRSV", "A*02:01", 20.5, 300.0, 0.1, 12.3, 0.4, 0.25]]
    assert facts(neo)["By tier"]["value"] == "Pass 1, NoExpr 1"
    assert neo["files"][0]["uri"] == PRE + "pVACseq/"                           # pVACview: the folder
    fuse = sec["Neoantigens from fusions (pVACfuse)"]["tables"][0]
    assert fuse["rows"] == [["GENEC_GENED", "PEPTIDEAA", "A*02:01", 30.0, 1.0, 0.3, 15, 2]] and fuse["total"] == 1
    others = [f["label"] for f in sec["Other files"]["files"]]
    assert others == ["Tumor DNA alignments (CRAM)"]


def test_a_class_i_allele_the_typing_disagrees_with_is_hinted():
    objs = outputs()
    objs["hla_typing/consensus_calls.txt"] = b"HLA-A*02:01,HLA-A*03:01,HLA-B*07:02,HLA-B*44:02,HLA-C*07:01,HLA-C*07:02"
    s = immunonx.summarize({}, files_of(objs))
    head = {h["label"]: h for h in s["headline"]}
    assert head["HLA class I"]["value"] == "differs from the typing" and head["HLA class I"]["hint"] == "warn"
    assert by_title(s)["HLA"]["tables"][0]["row_hints"] == [None, "warn", None]


def test_missing_files_are_listed_and_the_rest_still_summarized():
    objs = {k: v for k, v in outputs().items() if not k.startswith(("qc/", "pVACfuse/"))}
    s = immunonx.summarize({}, files_of(objs))
    validate_summary(s)
    assert s["status"] == "partial"
    assert "Somalier pairs: not among the run's files" in s["problems"]
    assert any(p.startswith("pVACfuse") for p in s["problems"])
    assert by_title(s)["HLA"]["tables"]


def test_a_summarizer_that_breaks_says_so():
    def boom(uri):
        raise RuntimeError("x")
    s = immunonx.summarize({}, Files(PRE, [{"uri": PRE + "hla_typing/clinical_calls.txt"}], boom))
    assert s["status"] == "partial" and "HLA given to the run: could not be read (RuntimeError)" in s["problems"]
    s = immunonx.summarize({}, None)
    validate_summary(s)
    assert s["status"] == "failed" and s["problems"][0].startswith("the summarizer stopped")


def test_tables_are_capped_and_count_the_rest():
    t = summaries.table(["a"], [[i] for i in range(70)])
    assert len(t["rows"]) == 50 and t["total"] == 70


# ---------------------------------------------------------------- the worker's summarize step
class SummaryLims:
    def __init__(self, runs):
        self.runs_, self.put = runs, []

    def runs(self, states=None, workflow=None, participant=None):
        return [r for r in self.runs_ if r["workflow"] == workflow and r["state"] in (states or [])]

    def put_summary(self, run_id, body):
        self.put.append((run_id, body))
        if body["status"] != "failed" and run_id == "wrk-000009":
            raise LimsError(400, {"error": "bad"}, "summary")
        return {}


def settings():
    return Settings.build({"gcp": {"project_id": "example-project", "region": "us-east1"},
                           "buckets": {"incoming": "example-incoming", "data": "example-data",
                                       "workflows": "example-workflows", "results": "example-results",
                                       "refs": "example-refs"}})


def run(n, summary=None, state="succeeded", wf="immunonx"):
    return {"run_id": f"wrk-{n:06d}", "workflow": wf, "state": state, "participant": "P101",
            "results_uri": f"gs://example-results/P101/{wf}/wrk-{n:06d}/", "summary": summary}


def publish(gcs, r, objs):
    for rel, b in objs.items():
        gcs.write_bytes(r["results_uri"] + rel, b)
    gcs.write_json(r["results_uri"] + "_run/outputs.json", {"schema_version": 1, "run_id": r["run_id"], "files": [
        {"uri": r["results_uri"] + rel, "size": len(b), "md5": "0" * 32, "kind": "immunonx.x"} for rel, b in objs.items()]})


def test_the_worker_summarizes_new_and_outdated_runs_a_few_per_tick():
    gcs = FakeGcs()
    runs = [run(1, {"summarizer": immunonx.NAME, "status": "ok", "updated": "x"}),   # current: skipped
            run(2, {"summarizer": "immunonx/0", "status": "ok", "updated": "x"}),    # older version: again
            run(3), run(4), run(5, state="failed")]
    for r in runs:
        publish(gcs, r, outputs())
    lims = SummaryLims(runs)
    w = Runs(settings(), lims, gcs, None)
    out = Summary()
    w.summarize(out)
    assert out.summarized == 2 and [p[0] for p in lims.put] == ["wrk-000002", "wrk-000003"]
    assert lims.put[0][1]["summarizer"] == immunonx.NAME and lims.put[0][1]["status"] == "partial"


def test_a_run_without_outputs_or_a_refused_summary_gets_a_failed_one():
    gcs = FakeGcs()
    lims = SummaryLims([run(8), run(9)])
    publish(gcs, run(9), outputs())
    Runs(settings(), lims, gcs, None).summarize(Summary())
    assert [(r, b["status"]) for r, b in lims.put] == [("wrk-000008", "failed"), ("wrk-000009", "partial"),
                                                       ("wrk-000009", "failed")]
    assert lims.put[0][1]["problems"] == ["the run's list of result files (outputs.json) could not be read"]


def test_a_lims_without_summaries_is_left_alone():
    r = run(1)
    r.pop("summary")
    lims = SummaryLims([r])
    Runs(settings(), lims, FakeGcs(), None).summarize(Summary())
    assert lims.put == []


def test_big_files_are_not_downloaded():
    gcs = FakeGcs()
    r = run(3)
    publish(gcs, r, outputs())
    out = gcs.read_json(r["results_uri"] + "_run/outputs.json")
    for f in out["files"]:
        if f["uri"].endswith("variants.final.annotated.tsv"):
            f["size"] = 10 ** 9
    gcs.write_json(r["results_uri"] + "_run/outputs.json", out)
    lims = SummaryLims([r])
    Runs(settings(), lims, gcs, None).summarize(Summary())
    assert "final variant table: could not be read (ValueError)" in lims.put[0][1]["problems"]


# ---------------------------------------------------------------- against the real LIMS
needs_lims = pytest.mark.skipif(not os.environ.get("IGI_LIMS_DIR"), reason="IGI_LIMS_DIR names no igi-lims checkout")


@needs_lims
def test_the_lims_stores_and_reports_a_summary():
    """A QC run stands in for any workflow: the worker is given a summarizer table naming it."""
    from lims_backends import RealLims
    from test_runs import confirmed_library
    from igi_automaton import contracts
    lims = RealLims(os.environ["IGI_LIMS_DIR"])
    try:
        w = lambda m, p, b=None: lims.send(m, "/api" + p, b, None)
        lid = confirmed_library(lims)
        st, r = w("POST", "/runs", {"workflow": "qc", "version": "1.0.0-dev", "runner": "raft", "participant": "P101",
                                    "input_library_ids": [lid], "params": {}, "bypass_ids": [],
                                    "idempotency_key": contracts.idempotency_key("qc", "1.0.0-dev", [lid], {})})
        assert st == 201, r
        rid = r["run_id"]
        assert r["summary"] is None
        results = f"gs://example-results/P101/qc/{rid}/"
        body = immunonx.summarize({}, files_of(outputs(), results))
        assert w("PUT", f"/runs/{rid}/summary", body)[0] == 409                  # not succeeded yet
        for patch in ({"state": "running", "batch_job_id": "j", "started": "2099-01-01T00:00:00Z", "results_uri": results},
                      {"state": "succeeded", "ended": "2099-01-01T01:00:00Z"}):
            st, r = w("PATCH", f"/runs/{rid}", patch)
            assert st == 200, r
        gcs = FakeGcs()
        publish(gcs, r, outputs())
        table = {"qc": ("qc/1", immunonx.summarize)}
        out = Summary()
        Runs(settings(), Lims(lims.send), gcs, None).summarize(out, table)
        assert out.summarized == 1
        st, r = w("GET", f"/runs/{rid}")
        assert r["summary"]["summarizer"] == immunonx.NAME and r["summary"]["status"] == "partial"
        out = Summary()
        Runs(settings(), Lims(lims.send), gcs, None).summarize(out, {"qc": (immunonx.NAME, immunonx.summarize)})
        assert out.summarized == 0                                                 # current: not again
        assert w("PUT", f"/runs/{rid}/summary", dict(body, headline=[{"label": "x"}]))[0] == 400
    finally:
        lims.close()


# ---------------------------------------------------------------- QC
QCS = ["Dataset", "Patient_Name", "Run_Name", "Sequencing_Method", "Platform", "Read_Type", "Sample_Type", "qc_status",
       "inferred_sex", "input_reads", "read_len_median", "projected_depth", "frac_human", "contamination",
       "tenx_chemistry"]
QCC = ["Dataset", "Patient_Name", "Run_Name", "check", "status", "observed", "expected", "detail"]
QCR = ["sample_a", "sample_b", "patient_a", "patient_b", "same_patient_claimed", "relatedness", "ibs0", "ibs2",
       "shared_sites", "threshold", "verdict", "earlier_sample"]


def qc_outputs() -> dict[str, bytes]:
    rep = "qc/qc_report/"
    return {
        rep + "qc_samples.tsv": tsv(QCS, [
            ["IGI", "P101", "ad-wes-tumor", "WES", "Illumina", "short-read", "tumor", "PASS", "male", "1000", "150",
             "120.4", "0.9999", "0.0003", ""],
            ["IGI", "P101", "nd-wes-normal", "WES", "Illumina", "short-read", "normal", "FAIL", "male", "900", "150",
             "8.2", "0.9999", "0.0", ""],
            ["IGI", "P101", "ar-tcr-tumor", "scTCR-Seq", "Illumina", "short-read", "tumor", "WARN", "unknown", "500",
             "90", "", "0.99", "", "5' v1/v2"]]),
        rep + "qc_checks.tsv": tsv(QCC, [
            ["IGI", "P101", "ad-wes-tumor", "reads.depth", "PASS", "1,000 reads", ">= 500", ""],
            ["IGI", "P101", "ad-wes-tumor", "identity.patient", "PASS", "matches 2/2 other P101 samples", "", ""],
            ["IGI", "P101", "nd-wes-normal", "reads.coverage", "FAIL", "8.2x", ">= 20x", "too shallow"],
            ["IGI", "P101", "nd-wes-normal", "identity.patient", "PASS", "matches 2/2 other P101 samples", "", ""],
            ["IGI", "P101", "ar-tcr-tumor", "identity.patient", "WARN", "9 informative sites", ">= 500",
             "too few genotyped sites to confirm identity"],
            ["IGI", "P101", "ar-tcr-tumor", "info.strandedness", "NA", "0.0% of spliced reads sense", "", "informational"],
            ["IGI", "P101", "ad-wes-tumor", "reads.duplication", "NA", "", "", ""]]),
        rep + "qc_relatedness.tsv": tsv(QCR, [
            ["IGI__P101__ad-wes-tumor", "IGI__P101__nd-wes-normal", "P101", "P101", "True", "0.98", "0", "900", "910",
             "0.6", "MATCH", ""],
            ["IGI__P101__ad-wes-tumor", "IGI__P101__ar-tcr-tumor", "P101", "P101", "True", "-2.0", "0", "5", "7", "0.6",
             "INSUFFICIENT", ""]]),
        rep + "qc_report.html": b"<html></html>",
    }


def test_qc_summary_gathers_quick_qc_verdicts():
    from igi_automaton.summaries import qc
    s = qc.summarize({}, files_of(qc_outputs(), "gs://example-results/P101/qc/wrk-000003/"))
    validate_summary(s)
    assert s["summarizer"] == "qc/1" and s["status"] == "ok", s["problems"]
    head = {h["label"]: h for h in s["headline"]}
    assert head["QC verdicts"]["value"] == "PASS 1, WARN 1, FAIL 1" and head["QC verdicts"]["hint"] == "fail"
    assert head["Same person"]["value"] == "2 of 3 confirmed" and head["Same person"]["hint"] == "warn"
    assert head["Sex from DNA"]["value"] == "male" and head["Contamination (highest)"]["value"] == "0.03%"
    sec = by_title(s)
    libs = sec["Libraries"]["tables"][0]
    assert libs["row_hints"] == ["ok", "fail", "warn"]
    assert libs["rows"][1][:4] == ["nd-wes-normal", "Illumina short-read", "FAIL", "reads.coverage"]
    assert "10x chemistry" in libs["columns"]
    bad = sec["Checks that did not pass"]["tables"][0]["rows"]
    assert [r[:3] for r in bad] == [["nd-wes-normal", "reads.coverage", "FAIL"],
                                    ["ar-tcr-tumor", "identity.patient", "WARN"]]
    pairs = sec["Same person"]["tables"][1]
    assert pairs["rows"] == [["ad-wes-tumor", "ar-tcr-tumor", -2.0, 7, "INSUFFICIENT", "yes"]]
    assert pairs["row_hints"] == ["warn"] and "1 of 2 comparisons" in pairs["caption"]
    assert [r[1] for r in sec["Informational"]["tables"][0]["rows"]] == ["info.strandedness"]
    assert [f["label"] for f in sec["Files"]["files"]][0] == "QC report (HTML)"


def test_a_qc_run_without_its_report_says_so():
    from igi_automaton.summaries import qc
    s = qc.summarize({}, files_of({}, "gs://example-results/P101/qc/wrk-000003/"))
    validate_summary(s)
    assert s["status"] == "partial" and "QC verdicts per library: not among the run's files" in s["problems"]
    assert summaries.summarizers()["qc"][0] == "qc/1"
