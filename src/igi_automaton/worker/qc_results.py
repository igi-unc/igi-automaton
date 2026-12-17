"""quick-qc's report, as QC results the LIMS takes (POST /api/samples/<lims_number>/qc, one result per
library named L<library_id>). The worker reads it from the run's results after a QC run succeeds.

quick-qc writes qc_report/qc_samples.tsv (one row per library: qc_status, failed checks) and
qc_report/qc_checks.tsv (one row per check). Libraries are matched by Run_Name (raft_manifest.run_names).

The same-person verdict: quick-qc names it identity.patient; the gate reads the check named by
gate.identity_check (identity.same_person). PASS and FAIL carry over; anything else, including
quick-qc's WARN "no somalier profile" for a participant's only library, is NA (build spec: NA is
for types the check cannot assess and for a participant's only library).
"""
from __future__ import annotations

import csv
import io
import math
import re

QUICK_QC_IDENTITY = "identity.patient"
STATUSES = {"PASS", "WARN", "FAIL", "NA"}
_NAME = re.compile(r"^[A-Za-z0-9_.-]{1,64}$")


def _rows(text: str | None) -> list[dict]:
    if not text:
        return []
    return list(csv.DictReader(io.StringIO(text), delimiter="\t"))


IDENTITY_PREFIX = "identity."
CELL_BARCODES = "identity.cell_barcodes"   # quick-qc: a VDJ library's cells against the single-cell RNA library's
_RANK = {"FAIL": 3, "WARN": 2, "PASS": 1, "NA": 0}


def not_assessable(result: dict, library_type: str) -> dict:
    """A library type the identity checks cannot assess (gate.identity_unassessable_types: a TCR library covers
    too few somalier sites): its identity.* verdicts become NA, the original kept in the reason, and its QC status
    is the worst of the other checks, as quick-qc computes it. Unless quick-qc did assess it another way: a VDJ
    library whose cells it compared with the participant's single-cell RNA library (identity.cell_barcodes, not
    NA) keeps its identity verdicts. Returns the result, changed in place."""
    if any(c["check"] == CELL_BARCODES and c["status"] != "NA" for c in result["checks"]):
        return result
    changed = []
    for c in result["checks"]:
        if c["check"].startswith(IDENTITY_PREFIX) and c["status"] in ("WARN", "FAIL"):
            changed.append(c["check"])
            c["reason"] = (f"not assessed for {library_type}; quick-qc said {c['status']}"
                           + (f": {c['reason']}" if c.get("reason") else ""))[:500]
            c["status"] = "NA"
    if changed and result["qc_status"] in ("WARN", "FAIL"):
        _restatus(result)
    return result


def _restatus(result: dict) -> None:
    """QC status from the checks, as quick-qc computes it: the worst of them; PASS when none warns or fails."""
    worst = max((c["status"] for c in result["checks"]), key=lambda s: _RANK.get(s, 0), default="NA")
    result["qc_status"] = worst if worst in ("FAIL", "WARN") else "PASS"
    fails = [c["check"] for c in result["checks"] if c["status"] == "FAIL"]
    result["status_reason"] = f"failed: {','.join(fails)}"[:500] if fails else None


SEX_RECORDED = "identity.sex_recorded"


def recorded_sex(result: dict, inferred: str | None, recorded: str | None) -> dict:
    """Compares the sex quick-qc reads from a DNA library with the participant's recorded sex (female or male in the
    LIMS): PASS when they agree, FAIL when they differ (a swapped sample, or a wrong record: a person looks), NA when
    the reads gave no call. Adds nothing when no sex is recorded. Returns the result, changed in place."""
    if recorded not in ("female", "male"):
        return result
    got = (inferred or "").strip().lower()
    check = {"check": SEX_RECORDED, "observed": got or None, "expected": recorded}
    if got not in ("female", "male"):
        check.update(status="NA", reason="QC did not call sex from this library's reads")
    elif got == recorded:
        check.update(status="PASS", reason=None)
    else:
        check.update(status="FAIL", reason=f"the reads look {got} but the participant is recorded as {recorded}")
    result["checks"] = [c for c in result["checks"] if c["check"] != SEX_RECORDED][:99] + [check]
    _restatus(result)
    return result


def inferred_sex(samples_tsv: str | None, run_names: dict[int, str]) -> dict[int, str]:
    """{library_id: quick-qc's inferred_sex} from qc_samples.tsv."""
    by_name = {v: k for k, v in run_names.items()}
    return {by_name[r["Run_Name"].strip()]: (r.get("inferred_sex") or "").strip()
            for r in _rows(samples_tsv) if (r.get("Run_Name") or "").strip() in by_name}


def find(files: list[dict], name: str) -> str | None:
    for f in files:
        if f["uri"].endswith("/qc_report/" + name):
            return f["uri"]
    return None


def metrics_for(metrics: dict | None) -> dict:
    """quick-qc's per-library metrics.json as extra LIMS metrics: plain values only, named qq.<name> so they never
    collide with the metrics the LIMS validates itself."""
    out = {}
    for k, v in (metrics or {}).items():
        name = f"qq.{k}"
        if not _NAME.match(name):
            continue
        if isinstance(v, str):
            out[name] = v[:500]
        elif isinstance(v, bool) or (isinstance(v, (int, float)) and math.isfinite(v)):
            out[name] = v
    return out


def results(samples_tsv: str | None, checks_tsv: str | None, run_names: dict[int, str], identity_check: str,
            metrics: dict[int, dict] | None = None) -> dict[int, dict]:
    """{library_id: result} for every library quick-qc reported. A library missing from the report is absent."""
    by_name = {v: k for k, v in run_names.items()}
    out: dict[int, dict] = {}
    for r in _rows(samples_tsv):
        lid = by_name.get((r.get("Run_Name") or "").strip())
        if lid is None:
            continue
        status = (r.get("qc_status") or "").strip().upper()
        failed = (r.get("failed_checks") or "").strip()
        out[lid] = {"library": f"L{lid}", "qc_status": status if status in STATUSES else "NA",
                    "status_reason": f"failed: {failed}"[:500] if failed else None, "checks": []}
    for c in _rows(checks_tsv):
        lid = by_name.get((c.get("Run_Name") or "").strip())
        if lid not in out:
            continue
        status = (c.get("status") or "").strip().upper()
        check = {"check": c.get("check", "").strip(), "status": status if status in STATUSES else "NA",
                 "observed": (c.get("observed") or "")[:300] or None, "expected": (c.get("expected") or "")[:300] or None,
                 "reason": (c.get("detail") or "")[:500] or None}
        if not check["check"]:
            continue
        out[lid]["checks"].append(check)
        if check["check"] == QUICK_QC_IDENTITY and identity_check != QUICK_QC_IDENTITY:
            out[lid]["checks"].append({"check": identity_check,
                                       "status": status if status in ("PASS", "FAIL") else "NA",
                                       "observed": check["observed"], "expected": check["expected"],
                                       "reason": f"from quick-qc {QUICK_QC_IDENTITY} ({status or 'none'})"})
    for lid, r in out.items():
        if metrics and metrics.get(lid):
            r["metrics"] = metrics_for(metrics[lid])
        r["checks"] = r["checks"][:100]
    return out
