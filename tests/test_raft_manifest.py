"""RAFT manifests built from run specs (WP6)."""
import json

import pytest

from igi_automaton import raft_manifest as rm
from igi_automaton.contracts import CONTRACTS


def test_file_prefix():
    assert rm.file_prefix(["SQ00009_S1_L001_R2_001.fastq.gz", "SQ00009_S1_L001_R1_001.fastq.gz"]) == "SQ00009_S1_L001"
    assert rm.file_prefix(["x_tumor_ont_wgs.fastq.gz"]) == "x_tumor_ont_wgs"
    assert rm.file_prefix(["m84001_hifi.bam"]) == "m84001_hifi.bam"
    assert rm.file_prefix(["lib_1.fq.gz", "lib_2.fq.gz"]) == "lib"
    with pytest.raises(ValueError):
        rm.file_prefix(["a_R1.fastq.gz", "b_R2.fastq.gz"])


def test_example_spec_builds_a_manifest():
    spec = json.loads((CONTRACTS / "examples" / "run_spec" / "lens_p105.json").read_text())
    spec["libraries"][1]["files"].append({"uri": spec["libraries"][1]["files"][0]["uri"].replace("_R1", "_R2"),
                                          "md5": "0" * 32})
    spec["libraries"][2]["files"].append({"uri": spec["libraries"][2]["files"][0]["uri"].replace("_R1", "_R2"),
                                          "md5": "0" * 32})
    lines = rm.build(spec).splitlines()
    assert lines[0].split("\t") == rm.COLUMNS
    rows = [dict(zip(rm.COLUMNS, ln.split("\t"))) for ln in lines[1:]]
    assert [r["Run_Name"] for r in rows] == ["ad-wes-tumor", "nd-wes-normal", "ar-rna-tumor"]
    assert rows[1]["Normal"] == "TRUE" and rows[0]["Normal"] == "FALSE" and rows[2]["Sequencing_Method"] == "RNA-Seq"
    assert {r["Dataset"] for r in rows} == {"IGI"} and {r["Patient_Name"] for r in rows} == {"P105"}
    assert rows[0]["File_Prefix"] == "lib1"


def test_hla_alleles_go_on_every_row():
    from igi_automaton import contracts
    spec = json.loads((CONTRACTS / "examples" / "run_spec" / "lens_p105.json").read_text())
    six = ["HLA-A*02:01", "HLA-A*24:02", "HLA-B*07:02", "HLA-B*44:02", "HLA-C*05:01", "HLA-C*07:02"]
    spec["hla_alleles"] = six
    contracts.validate("run_spec", spec)
    lines = rm.build(spec).splitlines()
    assert lines[0].split("\t") == rm.COLUMNS + ["Alleles"]
    assert {ln.split("\t")[-1] for ln in lines[1:]} == {",".join(six)}
    spec["hla_alleles"] = six[:5]
    with pytest.raises(Exception):
        contracts.validate("run_spec", spec)


def test_two_libraries_of_one_type_get_distinct_run_names():
    libs = [{"library_id": 7, "library_type": "ar-rna-tumor"}, {"library_id": 9, "library_type": "ar-rna-tumor"},
            {"library_id": 3, "library_type": "ad-wes-tumor"}]
    assert rm.run_names(libs) == {7: "ar-rna-tumor-l7", 9: "ar-rna-tumor-l9", 3: "ad-wes-tumor"}


def test_a_topup_shares_its_librarys_run_name():
    libs = [{"library_id": 7, "library_type": "ar-rna-tumor"}, {"library_id": 12, "library_type": "ar-rna-tumor", "topup_of": 7},
            {"library_id": 3, "library_type": "ad-wes-tumor"}]
    assert rm.run_names(libs) == {7: "ar-rna-tumor", 12: "ar-rna-tumor", 3: "ad-wes-tumor"}
    libs.append({"library_id": 9, "library_type": "ar-rna-tumor"})
    assert rm.run_names(libs) == {7: "ar-rna-tumor-l7", 12: "ar-rna-tumor-l7", 3: "ad-wes-tumor", 9: "ar-rna-tumor-l9"}
