"""Vendor checksum manifests (build spec, Delivery completeness).

Two forms: a checksum list in md5sum format (`<md5>  <path>`, `<md5> *<path>`, or BSD
`MD5 (<path>) = <md5>`), and a per-file sidecar `<file>.md5` holding the hash, optionally followed by
a name. Paths resolve relative to the manifest's own folder.
"""
from __future__ import annotations

import posixpath
import re

MAX_MANIFEST_BYTES = 16 * 1024 * 1024
_LIST_NAME = re.compile(r"(^|[._-])(md5|md5sums?|checksums?|md5_?checksums?)(\.(txt|tsv|csv|md5))?$", re.I)
_GNU = re.compile(r"^\\?([0-9a-fA-F]{32})\s+\*?(.+?)\s*$")
_BSD = re.compile(r"^MD5\s*\((.+)\)\s*=\s*([0-9a-fA-F]{32})\s*$")
_BARE = re.compile(r"^([0-9a-fA-F]{32})\s*$")


def is_manifest_name(path: str) -> bool:
    base = posixpath.basename(path)
    return base.lower().endswith(".md5") or bool(_LIST_NAME.search(base))


def _clean(folder: str, rel: str) -> str | None:
    rel = rel.strip().replace("\\", "/")
    if rel.startswith("./"):
        rel = rel[2:]
    if not rel or rel.startswith("/"):
        return None
    joined = posixpath.normpath(posixpath.join(folder, rel)) if folder else posixpath.normpath(rel)
    if joined.startswith("../") or joined == "..":
        return None
    return joined


def parse(path: str, text: str) -> tuple[dict[str, str], list[str]]:
    """({delivery-relative path: md5}, problems). `path` is the manifest's path within the delivery."""
    folder = posixpath.dirname(path)
    base = posixpath.basename(path)
    out: dict[str, str] = {}
    problems: list[str] = []
    lines = [ln for ln in text.splitlines() if ln.strip() and not ln.lstrip().startswith("#")]
    sidecar_target = base[:-4] if base.lower().endswith(".md5") else None
    for n, line in enumerate(lines, 1):
        line = line.strip()
        m = _BARE.match(line)
        if m and sidecar_target:
            target, md5 = _clean(folder, sidecar_target), m.group(1)
        elif (m := _GNU.match(line)):
            target, md5 = _clean(folder, m.group(2)), m.group(1)
            if sidecar_target and len(lines) == 1:      # a sidecar that also names its file
                target = _clean(folder, m.group(2)) or _clean(folder, sidecar_target)
        elif (m := _BSD.match(line)):
            target, md5 = _clean(folder, m.group(1)), m.group(2)
        else:
            problems.append(f"line {n} is not an md5 checksum line")
            continue
        if target is None:
            problems.append(f"line {n} names a path outside the delivery")
            continue
        md5 = md5.lower()
        if target in out and out[target] != md5:
            problems.append(f"line {n} gives a second, different checksum for one file")
        out[target] = md5
    return out, problems
