"""Sample sheets: a delivery's own map from read files to output IDs (build spec, Association).

When file names do not carry the output ID, the vendor (or whoever prepares the delivery) can add a
sample sheet. It is a tab- or comma-separated file named ``sample_sheet.tsv``, ``samplesheet.csv``,
``sample_map.tsv`` and the like, with a header row:

    file                                    output_id   lims_number   library_type
    000065/tumor_wes_R1.fastq.gz            SQ00001     000065        ad-wes-tumor
    000068/GEX_S1_L00*_R?_001.fastq.gz      SQ00012

``file`` is a path relative to the sheet's folder, or a pattern (``*``, ``?``, ``[...]``).
``output_id`` is required. ``lims_number`` and ``library_type`` are optional cross-checks: when given,
they must agree with the submitted library, or the files are left for the person confirming. Other
columns are ignored. Like any other file, the sheet needs a checksum (a manifest line or a ``.md5``
sidecar): only a verified sheet is read (from the incoming bucket, where it stays until confirmation).
"""
from __future__ import annotations

import csv
import fnmatch
import io
import posixpath
import re
from dataclasses import dataclass

from .manifests import _clean

MAX_SHEET_BYTES = 4 * 1024 * 1024
_NAME = re.compile(r"(^|[._-])(sample[_-]?sheet|sample[_-]?map)s?\.(tsv|csv|txt)$", re.I)
OUTPUT_ID = re.compile(r"SQ\d{5}")
_COLUMNS = {"file": ("file", "path", "file_name", "filename"), "output_id": ("output_id", "output id", "outputid"),
            "lims_number": ("lims_number", "lims number", "tube"), "library_type": ("library_type", "library type")}


@dataclass(frozen=True)
class Entry:
    pattern: str                 # delivery-relative path or pattern, as incoming_path
    output_id: str
    lims_number: str | None
    library_type: str | None
    sheet: str                   # the sheet's incoming_path


def is_sheet_name(path: str) -> bool:
    return bool(_NAME.search(posixpath.basename(path)))


def parse(path: str, text: str) -> tuple[list[Entry], list[str]]:
    """(entries, problems). `path` is the sheet's incoming_path; patterns resolve relative to its folder."""
    folder = posixpath.dirname(path)
    lines = [ln for ln in text.splitlines() if ln.strip() and not ln.lstrip().startswith("#")]
    if not lines:
        return [], ["the sheet is empty"]
    delim = "\t" if "\t" in lines[0] else ","
    rows = list(csv.reader(io.StringIO("\n".join(lines)), delimiter=delim))
    header = [h.strip().lower() for h in rows[0]]
    col = {}
    for key, names in _COLUMNS.items():
        for i, h in enumerate(header):
            if h in names:
                col[key] = i
                break
    if "file" not in col or "output_id" not in col:
        return [], ["the header needs a file column and an output_id column"]
    out, problems = [], []
    for n, row in enumerate(rows[1:], 2):
        def get(key):
            i = col.get(key)
            v = row[i].strip() if i is not None and i < len(row) else ""
            return v or None
        f, oid = get("file"), get("output_id")
        target = _clean(folder, f) if f else None
        if target is None:
            problems.append(f"row {n}: no file, or a path outside the delivery")
            continue
        if not oid or not OUTPUT_ID.fullmatch(oid):
            problems.append(f"row {n}: output_id must look like SQ00012")
            continue
        lims = get("lims_number")
        if lims is not None and not re.fullmatch(r"\d{6}", lims):
            problems.append(f"row {n}: lims_number must be six digits")
            lims = None
        out.append(Entry(target, oid, lims, get("library_type"), path))
    return out, problems


def assign(paths: list[str], entries: list[Entry]) -> tuple[dict[str, Entry], list[str]]:
    """({read file path: its entry}, problems). A file two rows give different output IDs is left out."""
    out, problems = {}, []
    for p in paths:
        hits = {e.output_id: e for e in entries if p == e.pattern or fnmatch.fnmatchcase(p, e.pattern)}
        if len(hits) == 1:
            out[p] = next(iter(hits.values()))
        elif len(hits) > 1:
            problems.append(f"a file is given {len(hits)} different output IDs")
    return out, problems
