"""The ImmunoNX summary (analysis-wdls immuno.wdl, as the Cromwell runner publishes it).

Paths are those of the runner's published outputs under the run's results prefix: hla_typing/, qc/, somatic/,
rnaseq/, pVACseq/, pVACfuse/, pVACsplice/, germline/, variants_final_annotated_tsv/.

Hints, for reading only:
- Same person (Somalier relatedness of tumor and normal DNA): ok at 0.8 or more, warn from 0.5, fail below 0.5.
  The same person scores near 1; tumors with much loss of heterozygosity score lower.
- Contamination (VerifyBamID FREEMIX): warn at 0.03 or more, the usual cut-off for a contaminated sample.
- HLA: warn when a class I allele given to the run is not among the consensus calls, or the other way round.
- Neoantigens and variants carry no hints: pVACtools' own Tier column says what it thinks of each candidate.

The FDA metric tables (qc/*_table*.csv) are not shown: their sequencing platform and kit fields are pipeline
defaults, not facts about the data.
"""
from __future__ import annotations

import json
import re
from collections import Counter

from . import Files, count, fact, failed, link, num, pct, section, summary, table

NAME = "immunonx/2"   # 2: the pVACview note points at the LIMS links to pVACview as a service
TOP = 25


def summarize(run: dict, files: Files) -> dict:
    try:
        return _summarize(run, files)
    except Exception as e:                           # noqa: BLE001 - a broken summary still says so
        return failed(NAME, f"the summarizer stopped: {type(e).__name__}: {str(e)[:200]}")


def _summarize(run: dict, files: Files) -> dict:
    head, sections = [], []
    hla_head, hla = _hla(files)
    sections.append(hla)
    id_head, ident = _identity(files)
    sections.append(ident)
    qc_head, qc = _qc(files)
    sections.append(qc)
    som_head, som = _somatic(files)
    sections.append(som)
    fus_head, fus = _fusions(files)
    sections.append(fus)
    neo_head, neo = _neoantigens(files)
    sections.extend(neo)
    sections.append(_other_files(files))
    head = [id_head, *qc_head, hla_head, som_head, fus_head, neo_head]
    return summary(NAME, head, sections, files.problems)


# ---------------------------------------------------------------- HLA
def _alleles(text: str | None) -> list[str]:
    if not text:
        return []
    out = []
    for a in re.split(r"[,\s]+", text.strip()):
        a = a.strip()
        if a:
            out.append(a[4:] if a.startswith("HLA-") else a)
    return out


def _locus(a: str) -> str:
    return a.split("*", 1)[0]


def _hla(files: Files):
    given = _alleles(files.text(files.find("hla_typing/clinical_calls.txt"), "HLA given to the run"))
    consensus = _alleles(files.text(files.find("hla_typing/consensus_calls.txt"), "HLA consensus calls"))
    opti = {}
    for tissue in ("normal", "tumor"):
        rows = files.tsv(files.find(f"hla_typing/optitype_{tissue}_result.tsv"), f"OptiType {tissue} calls")
        if rows:
            opti[tissue] = [v for k, v in rows[0].items() if k and re.fullmatch(r"[ABC][12]", k) and v]
    loci = []
    for a in consensus + given + [x for v in opti.values() for x in v]:
        if _locus(a) not in loci:
            loci.append(_locus(a))
    order = {k: i for i, k in enumerate(["A", "B", "C", "DRB1", "DRB3", "DRB4", "DRB5", "DQA1", "DQB1", "DPA1", "DPB1"])}
    loci.sort(key=lambda k: (order.get(k, 99), k))
    rows, hints = [], []
    for loc in loci:
        g = sorted({a for a in given if _locus(a) == loc})
        c = sorted({a for a in consensus if _locus(a) == loc})
        row = [loc, ", ".join(g) or None, ", ".join(c) or None]
        row += [", ".join(sorted({a for a in opti.get(t, []) if _locus(a) == loc})) or None for t in ("normal", "tumor")]
        rows.append(row)
        hints.append("warn" if g and c and set(g) != set(c) else None)
    class1 = [a for a in given if _locus(a) in ("A", "B", "C")]
    agree = None
    if class1 and consensus:
        cons1 = {a for a in consensus if _locus(a) in ("A", "B", "C")}
        agree = set(class1) == cons1
    head = fact("HLA class I", None if agree is None else ("matches the typing" if agree else "differs from the typing"),
                None if agree is None else ("ok" if agree else "warn"),
                "The class I alleles given to the run against the consensus of the HLA typing tools.")
    note = ("Given to the run: the alleles the run used for binding predictions (class I from the LIMS). "
            "Consensus: the alleles the typing tools agree on; class II comes only from the typing.")
    sec = section("HLA", tables=[table(["Locus", "Given to the run", "Consensus", "OptiType normal", "OptiType tumor"],
                                       rows, hints=hints)] if rows else None,
                  files=[link(files, files.find("hla_typing/consensus_calls.txt"), "Consensus calls"),
                         link(files, files.find("hla_typing/mismatched_calls.txt"), "Calls that disagree"),
                         link(files, "hla_typing/", "All HLA typing files")], note=note)
    return head, sec


# ---------------------------------------------------------------- identity
def _identity(files: Files):
    rows = files.tsv(files.find("qc/concordance.somalier.pairs.tsv"), "Somalier pairs") or []
    if not rows:
        return None, section("Same person", files=[link(files, files.find("qc/concordance.somalier.pairs.tsv"),
                                                        "Somalier pairs")])
    r = rows[0]
    rel = num(r.get("relatedness"), 3)
    hint = None if rel is None else "ok" if rel >= 0.8 else "warn" if rel >= 0.5 else "fail"
    facts = [fact("Samples", f"{r.get('sample_a')} and {r.get('sample_b')}"),
             fact("Relatedness", rel, hint, "The same person scores near 1."),
             fact("Homozygous concordance", num(r.get("hom_concordance"), 3)),
             fact("Sites compared", int(num(r.get("n")) or 0) if r.get("n") else None)]
    return (fact("Same person (Somalier)", rel, hint),
            section("Same person", facts=facts, files=[link(files, files.find("qc/concordance.somalier.pairs.tsv"),
                                                            "Somalier pairs"),
                                                       link(files, files.find("qc/concordance.somalier.samples.tsv"),
                                                            "Somalier samples")]))


# ---------------------------------------------------------------- QC
def _flagstat(text: str | None) -> dict:
    out = {}
    for ln in (text or "").splitlines():
        m = re.match(r"(\d+) \+ (\d+) (.*)", ln)
        if not m:
            continue
        n, what = int(m.group(1)) + int(m.group(2)), m.group(3)
        if what.startswith("in total"):
            out["total"] = n
        elif what.startswith("duplicates"):
            out["dup"] = n
        elif what.startswith("mapped ("):
            out["mapped"] = n
        elif what.startswith("secondary"):
            out["secondary"] = n
        elif what.startswith("supplementary"):
            out["supplementary"] = n
    return out


def _picard(text: str | None) -> dict:
    """The first metrics row of a Picard metrics file, by column."""
    lines = [ln for ln in (text or "").splitlines() if ln and not ln.startswith("#")]
    if len(lines) < 2:
        return {}
    return dict(zip(lines[0].split("\t"), lines[1].split("\t")))


def _share(part, whole):
    return round(100 * part / whole, 1) if part is not None and whole else None


def _qc(files: Files):
    rows, hints, freemix = [], [], {}
    for tissue in ("tumor", "normal"):
        fs = _flagstat(files.text(files.find(f"qc/{tissue}.bam.flagstat"), f"{tissue} DNA flagstat"))
        hs = _picard(files.text(files.find(f"qc/{tissue}.roi-HsMetrics.txt"), f"{tissue} DNA target metrics"))
        vb = files.tsv(files.find(f"qc/{tissue}.VerifyBamId.selfSM"), f"{tissue} DNA contamination") or [{}]
        fm = num(vb[0].get("FREEMIX"), 4)
        freemix[tissue] = fm
        primary = (fs.get("total") or 0) - (fs.get("secondary") or 0) - (fs.get("supplementary") or 0)
        rows.append([f"{tissue.capitalize()} DNA", primary or None, _share(fs.get("mapped"), fs.get("total")),
                     _share(fs.get("dup"), fs.get("total")), num(hs.get("MEAN_TARGET_COVERAGE"), 1),
                     pct(hs.get("PCT_TARGET_BASES_30X")), pct(hs.get("PCT_TARGET_BASES_100X")), fm, None, None])
        hints.append("warn" if fm is not None and fm >= 0.03 else None)
    fs = _flagstat(files.text(files.find("qc/MarkedSorted.bam.flagstat"), "tumor RNA flagstat"))
    rna = _picard(files.text(files.find("qc/rna_metrics.txt"), "tumor RNA metrics"))
    strand = _strandedness(files.text(files.find("qc/trimmed_read_1strandness_check.txt"), "RNA strandedness check"))
    primary = (fs.get("total") or 0) - (fs.get("secondary") or 0) - (fs.get("supplementary") or 0)
    rows.append(["Tumor RNA", primary or None, _share(fs.get("mapped"), fs.get("total")),
                 _share(fs.get("dup"), fs.get("total")), None, None, None, None,
                 pct(rna.get("PCT_MRNA_BASES")), strand])
    hints.append(None)
    cols = ["Sample", "Reads", "Mapped %", "Duplicates %", "Mean target coverage", "Targets ≥30× %",
            "Targets ≥100× %", "Contamination (FREEMIX)", "mRNA bases %", "Strandedness"]
    worst = max((v for v in freemix.values() if v is not None), default=None)
    head = [fact("Tumor DNA mean coverage", rows[0][4]), fact("Normal DNA mean coverage", rows[1][4]),
            fact("Contamination (highest FREEMIX)", worst, None if worst is None else "warn" if worst >= 0.03 else "ok")]
    sec = section("Sequencing QC", tables=[table(cols, rows, hints=hints)],
                  note="Coverage is over the exome capture's regions of interest. Reads count primary alignments.",
                  files=[link(files, files.find("qc/tumor.roi-HsMetrics.txt"), "Tumor DNA target metrics"),
                         link(files, files.find("qc/normal.roi-HsMetrics.txt"), "Normal DNA target metrics"),
                         link(files, files.find("qc/rna_metrics.txt"), "Tumor RNA metrics"),
                         link(files, files.find("qc/rna_coverage_by_transcript_position.pdf"),
                              "RNA coverage along transcripts (PDF)"),
                         link(files, "qc/", "All QC files")])
    return head, sec


def _strandedness(text: str | None) -> str | None:
    for ln in reversed((text or "").splitlines()):
        m = re.match(r"Data is likely (.+)", ln.strip())
        if m:
            return m.group(1).strip().rstrip(".")
    return None


# ---------------------------------------------------------------- somatic variants
def _pass_count(files: Files, rel: str | None, what: str) -> int | None:
    text = files.text(rel, what)
    if text is None:
        return None
    n = 0
    for ln in text.splitlines():
        if ln and not ln.startswith("#"):
            f = ln.split("\t", 7)
            if len(f) > 6 and f[6] in ("PASS", "."):
                n += 1
    return n


def _somatic(files: Files):
    callers = [("Mutect2", "somatic/mutect_filtered.vcf.gz"), ("Strelka2", "somatic/strelka_filtered.vcf.gz"),
               ("VarScan2", "somatic/varscan_filtered.vcf.gz"), ("Combined and filtered", "somatic/annotated_filtered.vcf.gz"),
               ("Structural variants (Manta)", "somatic/somaticSV.vcf.gz")]
    facts = [fact(f"{label} (PASS)", _pass_count(files, files.find(rel), label)) for label, rel in callers]
    rows = files.tsv(files.find("variants_final_annotated_tsv/variants.final.annotated.tsv"), "final variant table") or []
    tumor = next((c[:-3] for c in (rows[0] if rows else {}) if c.endswith("tumor-dna.AF")), None)
    normal = next((c[:-3] for c in (rows[0] if rows else {}) if c.endswith("normal-dna.AF")), None)
    cons = Counter((r.get("Consequence") or "").split("&")[0] for r in rows)
    facts.append(fact("Final somatic variants", len(rows) if rows else None,
                      note="After filtering and annotation (variants.final.annotated.tsv)."))
    facts += [fact(f"  {k.replace('_', ' ')}", v) for k, v in cons.most_common(6) if k]
    ranked = sorted(rows, key=lambda r: -(num(r.get(f"{tumor}.AF")) or 0) if tumor else 0)
    out = []
    for r in ranked:
        hgvsp = (r.get("HGVSp") or "").split(":", 1)[-1] or None
        out.append([r.get("SYMBOL") or None, (r.get("Consequence") or "").replace("_", " ") or None, hgvsp,
                    f"{r.get('CHROM')}:{r.get('POS')} {r.get('REF')}>{r.get('ALT')}",
                    num(r.get(f"{tumor}.AF"), 3) if tumor else None, count(r.get(f"{tumor}.DP")) if tumor else None,
                    num(r.get(f"{normal}.AF"), 3) if normal else None, r.get("set") or None])
    tab = table(["Gene", "Consequence", "Protein change", "Variant", "Tumor VAF", "Tumor depth", "Normal VAF",
                 "Callers"], out, caption=f"Highest tumor VAF first; the first {min(len(out), 50)} of {len(out)}.") if out else None
    head = fact("Somatic variants", len(rows) if rows else None)
    return head, section("Somatic variants", facts=facts, tables=[tab] if tab else None,
                         files=[link(files, files.find("variants_final_annotated_tsv/variants.final.annotated.tsv"),
                                     "All final variants (TSV)"),
                                link(files, files.find("somatic/annotated_filtered.vcf.gz"), "Filtered VCF"),
                                link(files, files.find("somatic/tumor.cns"), "Copy number segments (CNVkit)"),
                                link(files, "somatic/", "All somatic files")])


# ---------------------------------------------------------------- fusions
def _fusions(files: Files):
    rows = files.tsv(files.find("rnaseq/star-fusion.fusion_predictions.abridged.tsv"), "STAR-Fusion predictions") or []
    out = []
    for r in rows:
        try:
            annots = ", ".join(str(a) for a in json.loads(r.get("annots") or "[]"))
        except ValueError:
            annots = r.get("annots") or ""
        out.append([r.get("FusionName") or None, count(r.get("JunctionReadCount")), count(r.get("SpanningFragCount")),
                    num(r.get("FFPM"), 3), (r.get("SpliceType") or "").replace("_", " ").lower() or None,
                    r.get("LeftBreakpoint") or None, r.get("RightBreakpoint") or None, annots or None])
    fi = files.tsv(files.find("rnaseq/finspector.FusionInspector.fusions.abridged.tsv"), "FusionInspector fusions")
    facts = [fact("STAR-Fusion predictions", len(rows) if rows or fi is not None else None),
             fact("Confirmed by FusionInspector", len(fi) if fi is not None else None)]
    tab = table(["Fusion", "Junction reads", "Spanning fragments", "FFPM", "Splice type", "5' breakpoint",
                 "3' breakpoint", "Annotations"], out) if out else None
    return (fact("Fusions (STAR-Fusion)", len(rows) if rows else None),
            section("Fusions", facts=facts, tables=[tab] if tab else None,
                    files=[link(files, files.find("rnaseq/finspector.fusion_inspector_web.html"),
                                "FusionInspector report (HTML)", "Download and open in a browser."),
                           link(files, files.find("rnaseq/star-fusion.fusion_predictions.abridged.coding_effect.tsv"),
                                "Predictions with coding effect (TSV)"),
                           link(files, files.find("rnaseq/agfusion_results.zip"), "AGFusion protein plots (zip)")]))


# ---------------------------------------------------------------- neoantigens
TIERS = ["Pass", "Anchor", "Subclonal", "LowExpr", "NoExpr", "Poor", "PoorBinder", "RefMatch", "ProbPos"]


def _tiers(rows: list[dict]) -> str:
    c = Counter(r.get("Tier") or "?" for r in rows)
    keys = [t for t in TIERS if t in c] + sorted(k for k in c if k not in TIERS)
    return ", ".join(f"{k} {c[k]}" for k in keys)


def _neoantigens(files: Files):
    secs, head = [], None
    tools = [("pVACseq", "Neoantigens from somatic variants (pVACseq)", "pVACseq/"),
             ("pVACfuse", "Neoantigens from fusions (pVACfuse)", "pVACfuse/"),
             ("pVACsplice", "Neoantigens from splice variants (pVACsplice)", "pVACsplice/")]
    for tool, title, folder in tools:
        rel = next((r for r in sorted(files.uris) if r.startswith(folder)
                    and r.endswith(".Combined.all_epitopes.aggregated.tsv")), None)
        if rel is None:
            files.problems.append(f"{tool}: no aggregated candidate table")
            continue
        rows = files.tsv(rel, f"{tool} candidates")
        if rows is None:
            continue
        passing = sum(1 for r in rows if r.get("Tier") == "Pass")
        if tool == "pVACseq":
            head = fact("Neoantigen candidates (pVACseq)", f"{passing} Pass of {len(rows)}")
        cols, out = _neo_rows(tool, [r for r in rows if r.get("Tier") == "Pass"])
        shown = len(out)
        out = out[:TOP]
        facts = [fact("Candidates", len(rows)), fact("By tier", _tiers(rows) if rows else None)]
        what = "distinct peptides" if tool == "pVACfuse" else "candidates"
        tab = table(cols, out, caption=f"Pass tier in pVACtools' own order: the first {len(out)} of {shown} {what}.",
                    total=shown) if out else None
        view = None
        if tool == "pVACseq":
            view = link(files, folder, "pVACseq output folder (pVACview's input)",
                        "Where pVACview runs as a service, the links at the top of this page open these candidates in it. "
                        "Otherwise download the aggregated .tsv and .metrics.json files and load them in pVACview.")
        secs.append(section(title, facts=facts, tables=[tab] if tab else None,
                            files=[view, link(files, rel, "All candidates, one row per variant (TSV)"),
                                   link(files, rel.replace(".aggregated.tsv", ".tsv"),
                                        "All candidates, one row per peptide and allele (TSV)"),
                                   link(files, rel.replace("all_epitopes.aggregated.tsv", "filtered.tsv"),
                                        "Filtered candidates (TSV)")]))
    return head, secs


def _neo_rows(tool: str, rows: list[dict]):
    if tool == "pVACfuse":
        # one row per fusion transcript pair: the same peptide often comes from several pairs of one fusion
        cols = ["Fusion", "Best peptide", "Allele", "IC50 MT (nM)", "%ile MT", "Expression", "Read support",
                "Transcript pairs"]
        seen: dict[tuple, list] = {}
        for r in rows:
            key = (r.get("Gene"), r.get("Best Peptide"), r.get("Allele"))
            if key in seen:
                seen[key][-1] += 1
                continue
            seen[key] = [r.get("Gene"), r.get("Best Peptide"), r.get("Allele"), num(r.get("IC50 MT"), 1),
                         num(r.get("%ile MT"), 2), num(r.get("Expr"), 2), count(r.get("Read Support")), 1]
        return cols, list(seen.values())
    cols = ["Gene", "Change", "Best peptide", "Allele", "IC50 MT (nM)", "IC50 WT (nM)", "%ile MT", "RNA expr",
            "RNA VAF", "DNA VAF"]
    if tool == "pVACsplice":
        cols[1] = "Junction"
    return cols, [[r.get("Gene"), r.get("Junction Name") if tool == "pVACsplice" else r.get("AA Change"),
                   r.get("Best Peptide"), r.get("Allele"), num(r.get("IC50 MT"), 1), num(r.get("IC50 WT"), 1),
                   num(r.get("%ile MT"), 2), num(r.get("RNA Expr"), 2), num(r.get("RNA VAF"), 3),
                   num(r.get("DNA VAF"), 3)] for r in rows]


# ---------------------------------------------------------------- other files
def _other_files(files: Files):
    return section("Other files", files=[
        link(files, files.find("germline/merged_annotated.vcf_summary.html"), "Germline variants: VEP summary (HTML)"),
        link(files, files.find("germline/annotated.filtered.final.vcf.gz"), "Germline variants (VCF)"),
        link(files, files.find("rnaseq/gene_abundance.tsv"), "Gene expression (kallisto)"),
        link(files, files.find("rnaseq/stringtie_gene_expression.tsv"), "Gene expression (StringTie)"),
        link(files, files.find("pvacseq_annotated_expression_vcf_gz/annotated.expression.vcf.gz"),
             "Somatic VCF with expression, as pVACseq read it"),
        link(files, files.find("tumor_cram/tumor.cram"), "Tumor DNA alignments (CRAM)"),
        link(files, files.find("normal_cram/normal.cram"), "Normal DNA alignments (CRAM)"),
        link(files, files.find("rnaseq/MarkedSorted.bam"), "Tumor RNA alignments (BAM)"),
    ])
