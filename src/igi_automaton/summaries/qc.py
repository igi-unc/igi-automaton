"""The QC summary (quick-qc through RAFT, as the RAFT runner publishes it under qc/qc_report/).

quick-qc already judges every check: each library's verdict (PASS, WARN, FAIL) and each check's status go to
the LIMS QC page as they always have. The summary only gathers them per run, so hints follow quick-qc's own
statuses and add no thresholds of their own:
- a library or check that FAILed is fail, one that WARNed is warn, one that PASSed is ok;
- the same-person comparisons hint fail for a pair quick-qc called a mismatch and warn for one it could not judge
  (INSUFFICIENT: too few shared sites).
"""
from __future__ import annotations

from collections import Counter

from . import Files, count, fact, failed, link, num, pct, section, summary, table

NAME = "qc/1"
REPORT = "qc/qc_report/"
HINT = {"PASS": "ok", "WARN": "warn", "FAIL": "fail"}


def summarize(run: dict, files: Files) -> dict:
    try:
        return _summarize(run, files)
    except Exception as e:                           # noqa: BLE001 - a broken summary still says so
        return failed(NAME, f"the summarizer stopped: {type(e).__name__}: {str(e)[:200]}")


def _summarize(run: dict, files: Files) -> dict:
    samples = files.tsv(files.find(REPORT + "qc_samples.tsv"), "QC verdicts per library") or []
    checks = files.tsv(files.find(REPORT + "qc_checks.tsv"), "QC checks") or []
    pairs = files.tsv(files.find(REPORT + "qc_relatedness.tsv"), "same-person comparisons") or []
    by_lib: dict[str, list[dict]] = {}
    for c in checks:
        by_lib.setdefault(c.get("Run_Name") or "", []).append(c)

    verdicts = Counter(s.get("qc_status") or "?" for s in samples)
    worst = "fail" if verdicts.get("FAIL") else "warn" if verdicts.get("WARN") else "ok" if samples else None
    ident = [c for c in checks if c.get("check") == "identity.patient"]
    istat = Counter(c.get("status") for c in ident)
    ihint = "fail" if istat.get("FAIL") else "warn" if istat.get("WARN") else "ok" if ident else None
    dna_sex = sorted({s.get("inferred_sex") for s in samples
                      if (s.get("Sequencing_Method") or "").upper() in ("WES", "WGS") and s.get("inferred_sex")})
    contam = [num(s.get("contamination")) for s in samples if num(s.get("contamination")) is not None]
    head = [fact("Libraries", len(samples) if samples else None),
            fact("QC verdicts", ", ".join(f"{k} {verdicts[k]}" for k in ("PASS", "WARN", "FAIL", "?") if verdicts.get(k))
                 or None, worst),
            fact("Same person", f"{istat.get('PASS', 0)} of {len(ident)} confirmed" if ident else None, ihint,
                 "Each library's identity.patient check against the participant's other libraries."),
            fact("Sex from DNA", ", ".join(dna_sex) or None, "warn" if len(dna_sex) > 1 else None),
            fact("Contamination (highest)", f"{max(contam) * 100:.2f}%" if contam else None)]
    return summary(NAME, head, [_libraries(samples, by_lib), _not_passed(checks), _identity(ident, pairs),
                                _notes(checks), _files(files)], files.problems)


def _short(sample: str) -> str:
    """IGI__P105__ar-rna-tumor -> ar-rna-tumor (quick-qc's sample is Dataset__Patient__Run_Name)."""
    return sample.split("__")[-1] if sample else sample


def _libraries(samples: list[dict], by_lib: dict) -> dict | None:
    if not samples:
        return None
    rows, hints = [], []
    for s in samples:
        name = s.get("Run_Name")
        flagged = [c["check"] for c in by_lib.get(name, []) if c.get("status") in ("FAIL", "WARN")]
        contam = num(s.get("contamination"))
        rows.append([name, f"{s.get('Platform') or ''} {s.get('Read_Type') or ''}".strip() or None, s.get("qc_status"),
                     ", ".join(flagged) or None, count(s.get("input_reads")), count(s.get("read_len_median")),
                     num(s.get("projected_depth"), 1), pct(s.get("frac_human")),
                     None if contam is None else round(100 * contam, 2), s.get("inferred_sex") or None,
                     s.get("tenx_chemistry") or None])
        hints.append(HINT.get(s.get("qc_status")))
    cols = ["Library", "Platform", "Verdict", "Checks that did not pass", "Reads", "Median length",
            "Projected depth (×)", "Human %", "Contamination %", "Sex", "10x chemistry"]
    keep = [i for i in range(len(cols)) if i < 4 or any(r[i] is not None for r in rows)]
    return section("Libraries", tables=[table([cols[i] for i in keep], [[r[i] for i in keep] for r in rows],
                                              hints=hints)],
                   note="quick-qc's verdict per library; the LIMS QC page holds every check. Depth is projected "
                        "for the whole library from a subsample.")


def _not_passed(checks: list[dict]) -> dict | None:
    bad = [c for c in checks if c.get("status") in ("FAIL", "WARN")]
    bad.sort(key=lambda c: (c.get("status") != "FAIL", c.get("Run_Name") or "", c.get("check") or ""))
    if not checks:
        return None
    if not bad:
        return section("Checks that did not pass", facts=[fact("Checks", f"all {len(checks)} passed or are "
                                                                         "informational", "ok")])
    rows = [[c.get("Run_Name"), c.get("check"), c.get("status"), c.get("observed") or None,
             c.get("expected") or None, c.get("detail") or None] for c in bad]
    return section("Checks that did not pass", tables=[table(
        ["Library", "Check", "Status", "Observed", "Expected", "Detail"], rows,
        hints=[HINT.get(c.get("status")) for c in bad])])


def _identity(ident: list[dict], pairs: list[dict]) -> dict | None:
    if not ident and not pairs:
        return None
    tables = []
    if ident:
        tables.append(table(["Library", "Status", "Observed", "Detail"],
                            [[c.get("Run_Name"), c.get("status"), c.get("observed") or None,
                              (c.get("detail") or "")[:300] or None] for c in ident],
                            caption="Each library against the participant's other libraries, earlier ones included.",
                            hints=[HINT.get(c.get("status")) for c in ident]))
    odd = [p for p in pairs if p.get("verdict") != "MATCH"]
    if odd:
        odd.sort(key=lambda p: (p.get("verdict") == "INSUFFICIENT", p.get("sample_a") or ""))
        tables.append(table(["Library", "Compared with", "Relatedness", "Shared sites", "Verdict", "Same participant?"],
                            [[_short(p.get("sample_a")), _short(p.get("sample_b")), num(p.get("relatedness"), 3),
                              count(p.get("shared_sites")), p.get("verdict"),
                              "yes" if p.get("same_patient_claimed") == "True" else "no"] for p in odd],
                            caption=f"Pairs other than a match: {len(odd)} of {len(pairs)} comparisons.",
                            hints=["warn" if p.get("verdict") == "INSUFFICIENT" else "fail" for p in odd]))
    elif pairs:
        tables.append(table(["Comparisons", "Matches"], [[len(pairs), len(pairs)]]))
    return section("Same person", tables=tables)


def _notes(checks: list[dict]) -> dict | None:
    """quick-qc's informational findings (status NA with something observed): strandedness, allelic imbalance,
    sex from expression and the like."""
    notes = [c for c in checks if c.get("status") == "NA" and c.get("observed")]
    if not notes:
        return None
    return section("Informational", tables=[table(
        ["Library", "Check", "Observed", "Detail"],
        [[c.get("Run_Name"), c.get("check"), c.get("observed"), (c.get("detail") or "")[:300] or None] for c in notes])],
        note="Findings quick-qc reports without judging them.")


def _files(files: Files) -> dict | None:
    return section("Files", files=[
        link(files, files.find(REPORT + "qc_report.html"), "QC report (HTML)", "Download and open in a browser."),
        link(files, files.find(REPORT + "qc_checks.tsv"), "Every check (TSV)"),
        link(files, files.find(REPORT + "qc_samples.tsv"), "Per-library metrics (TSV)"),
        link(files, files.find(REPORT + "qc_relatedness.tsv"), "Every same-person comparison (TSV)"),
        link(files, "qc/", "All QC files"),
    ])
