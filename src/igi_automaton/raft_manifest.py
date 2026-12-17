"""RAFT manifests from run specs (WP6), shared by the runner and the worker.

One manifest row per sequencing data (output ID). Run_Name is the library type, whose prefix (ad, nd, ar)
RAFT reads as tumor/normal and DNA/RNA; a second library of one type in the same run gets
``-l<library id>``. A top-up's row shares its library's Run_Name, so RAFT merges them.
The worker uses the same mapping to read results back per library. Dataset is fixed, so file
staging paths never carry a sample ID.
"""
from __future__ import annotations

import posixpath
import re

from . import contracts

DATASET = "IGI"
COLUMNS = ["Patient_Name", "Dataset", "Run_Name", "File_Prefix", "Sequencing_Method", "Normal", "Group",
           "Platform", "Read_Type", "Sample_Type"]
SEQUENCING_METHOD = {"WES": "WES", "WGS": "WGS", "RNASEQ": "RNA-Seq", "SCRNA": "scRNA-Seq", "SCVDJ": "scTCR-Seq"}
PLATFORM = {"ILM": "Illumina", "ONT": "ONT", "PCB": "PacBio"}
_FASTQ = re.compile(r"\.(fastq|fq)\.gz$", re.I)


def lib_name(lib: dict) -> str:
    """What people call a library's sequencing data: its output ID (SQ00014), or lib-000014 without one."""
    return lib.get("output_id") or f"lib-{int(lib['library_id']):06d}"


def run_names(libraries: list[dict]) -> dict[int, str]:
    """{library_id: Run_Name}. A top-up (topup_of in the spec) shares its library's Run_Name: RAFT merges rows
    that differ only in File_Prefix, so a library's data are one sample."""
    root = lambda lib: lib.get("topup_of") or lib["library_id"]
    roots: dict[str, set] = {}
    for lib in libraries:
        roots.setdefault(lib["library_type"], set()).add(root(lib))
    return {lib["library_id"]: lib["library_type"] if len(roots[lib["library_type"]]) == 1
            else f"{lib['library_type']}-l{root(lib)}" for lib in libraries}


def file_prefix(basenames: list[str]) -> str:
    """RAFT's File_Prefix: paired reads share everything before the read part
    (SQ00009_S1_L001_R1_001.fastq.gz -> SQ00009_S1_L001); one FASTQ drops its extension; a BAM keeps
    its whole name, as RAFT expects."""
    names = sorted(basenames)
    if len(names) == 1:
        return _FASTQ.sub("", names[0])
    common = posixpath.commonprefix(names)
    cut = max(common.rfind("_"), common.rfind("."), common.rfind("-"))
    if cut <= 0:
        raise ValueError("the files of one library share no name prefix")
    return common[:cut]


def staged_name(library: dict, uri: str) -> str:
    """The file's name in RAFT's FASTQ folder: its name in the data bucket (its v2.3 name since 2026-12-16,
    the vendor's name before), which File_Prefix matches. Two libraries whose files share a name would
    collide, so each name must be unique within a run."""
    return posixpath.basename(uri)


def build(spec: dict, types: dict[str, dict] | None = None) -> str:
    types = types or {t["code"]: t for t in contracts.library_types()}
    names = run_names(spec["libraries"])
    seen: set[str] = set()
    alleles = ",".join(spec.get("hla_alleles") or [])
    columns = COLUMNS + (["Alleles"] if alleles else [])   # a patient's genotype goes on every row, as RAFT requires
    rows = ["\t".join(columns)]
    for lib in spec["libraries"]:
        t = types[lib["library_type"]]
        basenames = [staged_name(lib, f["uri"]) for f in lib["files"]]
        for b in basenames:
            if b in seen:
                raise ValueError("two libraries in one run have files with the same name")
            seen.add(b)
        row = {**_describe(spec["participant"], names[lib["library_id"]], t),
               "File_Prefix": file_prefix(basenames), "Group": spec.get("group") or "T0", "Alleles": alleles}
        rows.append("\t".join(row[c] for c in columns))
    return "\n".join(rows) + "\n"


def _describe(participant: str, run_name: str, t: dict) -> dict:
    """The manifest columns that say what a library is."""
    return {"Patient_Name": participant, "Dataset": DATASET, "Run_Name": run_name,
            "Sequencing_Method": SEQUENCING_METHOD[t["assay"]], "Normal": "TRUE" if t["role"] == "N" else "FALSE",
            "Platform": PLATFORM[t["platform"]], "Read_Type": "short-read" if t["platform"] == "ILM" else "long-read",
            "Sample_Type": "normal" if t["role"] == "N" else "tumor"}


PRIOR_COLUMNS = ["Dataset", "Patient_Name", "Run_Name", "Sequencing_Method", "Normal", "Sample_Type", "Platform",
                 "Read_Type", "somalier_extract", "pileup", "barcodes", "Label"]


def prior_samples(participant: str, priors: list[dict], types: dict[str, dict] | None = None) -> str:
    """quick-qc's prior_samples.tsv: one row per earlier library, {library_type, run_name (its Run_Name in the run
    that QC'd it, which names its identity files), somalier_extract, pileup (or None), barcodes (a short-read 10x
    library's cell-barcode counts, or None), label}."""
    types = types or {t["code"]: t for t in contracts.library_types()}
    rows = ["\t".join(PRIOR_COLUMNS)]
    for p in priors:
        row = {**_describe(participant, p["run_name"], types[p["library_type"]]),
               "somalier_extract": p["somalier_extract"], "pileup": p.get("pileup") or "",
               "barcodes": p.get("barcodes") or "", "Label": p.get("label") or ""}
        rows.append("\t".join(row[c] for c in PRIOR_COLUMNS))
    return "\n".join(rows) + "\n"
