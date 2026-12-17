"""Run summaries (build spec, Results): one summarizer per workflow that has one.

A summarizer reads a succeeded run's result files and returns what a person reads first, in the shape of the
contract's RunSummary (contracts/openapi/lims-automation.yaml): a few headline values, sections of facts and
tables, and links to files. The LIMS draws every workflow's summary the same way and never parses workflow
files itself, so what a workflow reports is decided here, per workflow.

A summarizer is a pure function of the run and a reader, so it can be tested without Cloud Storage:

    summarize(run: dict, files: Files) -> dict

Hints (ok, warn, fail) only help people read a page; they never gate anything. Each summarizer documents the
threshold behind each hint.
"""
from __future__ import annotations

import csv
import gzip
import io
from typing import Callable

SCHEMA_VERSION = 1
MAX_ROWS = 50
MAX_CELL = 300


class Files:
    """A run's published files, found by their path under the run's results prefix.

    read(uri) returns the file's bytes, or None when it cannot be read. Every file a summarizer wanted and could
    not find or read is listed in problems, so the summary says what it is missing."""

    def __init__(self, results_uri: str, outputs: list[dict], read: Callable[[str], bytes | None]):
        self.prefix = results_uri if results_uri.endswith("/") else results_uri + "/"
        self.uris = {f["uri"][len(self.prefix):]: f["uri"] for f in outputs if f["uri"].startswith(self.prefix)}
        self._read = read
        self.problems: list[str] = []

    def uri(self, rel: str) -> str | None:
        return self.uris.get(rel)

    def find(self, suffix: str) -> str | None:
        """The path of the one published file ending in suffix (the first, sorted, if there are several)."""
        hits = sorted(r for r in self.uris if r == suffix or r.endswith("/" + suffix) or r.endswith(suffix))
        return hits[0] if hits else None

    def bytes(self, rel: str | None, what: str) -> bytes | None:
        if rel is None or rel not in self.uris:
            self.problems.append(f"{what}: not among the run's files")
            return None
        try:
            data = self._read(self.uris[rel])
        except Exception as e:                       # noqa: BLE001 - a summary lists what it could not read
            self.problems.append(f"{what}: could not be read ({type(e).__name__})")
            return None
        if data is None:
            self.problems.append(f"{what}: could not be read")
        return data

    def text(self, rel: str | None, what: str) -> str | None:
        data = self.bytes(rel, what)
        if data is None:
            return None
        if rel.endswith(".gz"):
            try:
                data = gzip.decompress(data)
            except OSError:
                self.problems.append(f"{what}: not a gzip file")
                return None
        return data.decode("utf-8", errors="replace")

    def tsv(self, rel: str | None, what: str, delimiter: str = "\t") -> list[dict] | None:
        text = self.text(rel, what)
        if text is None:
            return None
        lines = [ln for ln in text.splitlines() if ln.strip()]
        if lines and lines[0].startswith("#"):
            lines[0] = lines[0][1:]
        return list(csv.DictReader(io.StringIO("\n".join(lines)), delimiter=delimiter))


def fact(label: str, value, hint: str | None = None, note: str | None = None) -> dict:
    out = {"label": label[:80], "value": cell(value)}
    if hint:
        out["hint"] = hint
    if note:
        out["note"] = note[:300]
    return out


def cell(v):
    if v is None or isinstance(v, (int, float)) and not isinstance(v, bool):
        return v
    return str(v)[:MAX_CELL]


def table(columns: list[str], rows: list[list], caption: str | None = None, hints: list | None = None,
          total: int | None = None) -> dict:
    out = {"columns": [c[:60] for c in columns], "rows": [[cell(v) for v in r] for r in rows[:MAX_ROWS]],
           "total": len(rows) if total is None else total}
    if caption:
        out["caption"] = caption[:300]
    if hints is not None and any(hints[:MAX_ROWS]):
        out["row_hints"] = list(hints[:MAX_ROWS])
    return out


def link(files: Files, rel: str | None, label: str, note: str | None = None) -> dict | None:
    """A link to a published file, or to a folder of them (rel ending in /), or None if there is none."""
    if rel is None:
        return None
    if rel.endswith("/"):
        if not any(r.startswith(rel) for r in files.uris):
            return None
        uri = files.prefix + rel
    else:
        uri = files.uri(rel)
        if uri is None:
            return None
    out = {"label": label[:100], "uri": uri}
    if note:
        out["note"] = note[:300]
    return out


def num(v, digits: int | None = None):
    """A float from a tool's text, or None; rounded when digits is given."""
    try:
        f = float(v)
    except (TypeError, ValueError):
        return None
    if f != f:                                       # NaN
        return None
    return round(f, digits) if digits is not None else f


def count(v):
    """An integer from a tool's text (which may write 35.000), or None."""
    f = num(v)
    return None if f is None else int(round(f))


def pct(v, digits: int = 1):
    f = num(v)
    return None if f is None else round(100 * f, digits)


def section(title: str, facts=None, tables=None, files=None, note: str | None = None) -> dict | None:
    out = {"title": title}
    if note:
        out["note"] = note[:1000]
    if facts:
        out["facts"] = facts[:40]
    if tables:
        out["tables"] = tables[:6]
    files = [f for f in (files or []) if f]
    if files:
        out["files"] = files[:40]
    return out if len(out) > 1 else None


def summary(name: str, headline: list, sections: list, problems: list[str], failed: bool = False) -> dict:
    return {"schema_version": SCHEMA_VERSION, "summarizer": name,
            "status": "failed" if failed else ("partial" if problems else "ok"),
            "headline": [h for h in headline if h][:8], "sections": [s for s in sections if s][:20],
            "problems": [p[:300] for p in problems][:50]}


def failed(name: str, why: str) -> dict:
    return summary(name, [], [], [why], failed=True)


def summarizers() -> dict[str, tuple[str, Callable]]:
    """workflow name -> (summarizer name with version, function)."""
    from . import immunonx, qc
    return {"immunonx": (immunonx.NAME, immunonx.summarize), "qc": (qc.NAME, qc.summarize)}
