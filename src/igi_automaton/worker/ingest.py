"""Ingest (WP4): verify vendor uploads, track delivery state, propose libraries, and copy confirmed files.

Build spec, Delivery completeness and Association. Every call recomputes from the incoming bucket
and the LIMS, so a repeated or missed event changes nothing; the scheduler tick catches up.

A delivery is one top-level folder under a vendor's incoming folder:
``<vendor folder>/<delivery folder>/<relative path>``. The LIMS keys files by ``incoming_path``,
which is ``<delivery folder>/<relative path>``. Files stay in the incoming bucket until a person confirms
the delivery: once it is complete each is held there (a temporary hold, so neither the vendor nor anyone
else can delete or replace it). Confirmation names each file (``data_name``: a reads file's nomenclature
v2.3 name, any other file's own relative path); the worker then copies it to
``gs://<data bucket>/deliveries/<delivery id>/<data_name>``, checks the copy, tells the LIMS, and deletes
the incoming object. Reads a person marked as belonging to no library are not copied: their hold is
released and a task asks someone to deal with them. A person may discard them in the LIMS, which sets a deadline
(``discard_after``, a grace period during which the discard can be undone); once it has passed the worker deletes
them (the confirmed generation only; a file uploaded again under that name since is left alone). Deliveries promoted on arrival before 2026-12-16
keep their original names.
"""
from __future__ import annotations

import hashlib
import logging
import posixpath
import re
from dataclasses import dataclass, field
from datetime import datetime, timezone
from typing import Callable

from .. import contracts
from . import manifests, samplesheets
from .checksums import Checksums, Pending
from .lims import Conflict, Lims
from .settings import Settings
from .storage import Gone, ObjectInfo, SourceChanged, Storage

log = logging.getLogger("igi.ingest")

READS = re.compile(r"\.(fastq|fq)(\.(gz|bz2|zst))?$|\.(bam|cram|pod5|fast5)$", re.I)
OUTPUT_ID = re.compile(r"(?<![A-Za-z0-9])SQ\d{5}(?!\d)")
LIMS_NUMBER = re.compile(r"(?<![0-9])\d{6}(?![0-9])")
DELIVERY_ROLES = ["subscribers_deliveries", "admins"]
# Library-type platforms (contracts/library_types.yaml) each kind of reads file can come from.
PLATFORM_OF_KIND = {"paired_fastq": {"ILM"}, "fastq": {"ONT", "ILM"}, "bam": {"PCB", "ONT"},
                    "cram": {"ILM"}, "signal": {"ONT"}}


def utcnow() -> datetime:
    return datetime.now(timezone.utc)


def _when(ts: str | None) -> datetime | None:
    if not ts:
        return None
    return datetime.fromisoformat(ts.replace("Z", "+00:00"))


def _key(*parts: str) -> str:
    """A task dedupe key: lowercase, safe characters only; file paths become a short hash."""
    return ":".join(p.lower() for p in parts)


def _path_hash(path: str) -> str:
    return hashlib.sha1(path.encode()).hexdigest()[:12]


@dataclass
class Outcome:
    delivery_id: str | None
    state: str | None
    promoted: list[str] = field(default_factory=list)
    tasks: list[str] = field(default_factory=list)
    proposals: int = 0
    discarded: list[str] = field(default_factory=list)     # left-out reads a person discarded, deleted this pass
    hashing: int = 0                     # files a hash job is reading
    note: str = ""


class Ingest:
    def __init__(self, settings: Settings, lims: Lims, storage: Storage, clock: Callable[[], datetime] = utcnow,
                 checksums: Checksums | None = None):
        self.s, self.lims, self.storage, self.clock = settings, lims, storage, clock
        self.checksums = checksums or Checksums(settings, storage)     # without Batch, large parts-uploads fail
        self.incoming = settings.buckets["incoming"]
        self.data = settings.buckets["data"]

    # ------------------------------------------------------------------ entry points

    def on_object(self, bucket: str, name: str) -> Outcome | None:
        """A storage event: re-evaluate the delivery the object belongs to."""
        if bucket != self.incoming:
            return None
        parts = name.split("/")
        if len(parts) < 3 or parts[0] not in self.s.vendors or not parts[1] or name.endswith("/"):
            log.info("ignoring an object outside any vendor delivery folder")
            return None
        return self.evaluate(parts[0], parts[1])

    def poll(self) -> list[Outcome]:
        """The tick: every delivery folder in the incoming bucket, plus every open delivery in the LIMS
        (timeouts and deliveries a person closed keep moving without new uploads) and every confirmed one
        with files still to copy."""
        pairs: set[tuple[str, str]] = set()
        for o in self.storage.list(self.incoming):
            parts = o.name.split("/")
            if len(parts) >= 3 and parts[0] in self.s.vendors and parts[1]:
                pairs.add((parts[0], parts[1]))
        folder_of = {code: folder for folder, code in self.s.vendors.items()}
        for d in self.lims.deliveries(["receiving", "incomplete", "associated"]):
            if d["vendor"] in folder_of and (d["state"] != "associated" or d.get("copying")):
                pairs.add((folder_of[d["vendor"]], d["folder"]))
        out = []
        for vfolder, dfolder in sorted(pairs):
            try:
                out.append(self.evaluate(vfolder, dfolder))
            except Exception:                      # one bad delivery must not stop the others
                log.exception("delivery evaluation failed")
        return out

    # ------------------------------------------------------------------ one delivery

    def evaluate(self, vfolder: str, dfolder: str) -> Outcome:
        vendor = self.s.vendors[vfolder]
        d = self.lims.delivery(vendor, dfolder)
        did = d["delivery_id"]
        base = f"{vfolder}/"
        objs: dict[str, ObjectInfo] = {}
        for o in self.storage.list(self.incoming, f"{vfolder}/{dfolder}/"):
            if not o.name.endswith("/"):
                objs[o.name[len(base):]] = o
        if d["state"] == "associated":
            return self._copy_confirmed(did, objs)
        detail = self.lims.delivery_detail(did)
        known = {f["incoming_path"]: f for f in detail["files"]}
        unverified = bool(detail["unverified"])
        out = Outcome(did, d["state"])

        listed, manifest_paths = self._read_manifests(dfolder, objs, known)
        updates: dict[str, dict] = {}

        # Checksums first, together: most come from Cloud Storage; large parts-uploads go to hash jobs.
        need = []
        for path, o in objs.items():
            k = known.get(path)
            if (k and k["state"] == "promoted") or path in manifest_paths:
                continue
            if k is not None and k["generation"] == o.generation and k.get("computed_md5"):
                continue
            if path in listed or unverified:
                need.append(o)
        hashed, pending = self.checksums.compute(self.incoming, need, did) if need else ({}, Pending())
        waiting = set(pending.started + pending.running + pending.failed)

        for path, o in sorted(objs.items()):
            k = known.get(path)
            if k and k["state"] == "promoted":
                continue                           # copied on arrival (before 2026-12-16); final
            is_manifest = path in manifest_paths
            same = k is not None and k["generation"] == o.generation
            computed = (k["computed_md5"] if same else None) or hashed.get(o.name)
            vendor_md5, mpath = listed.get(path, (None, None))
            if computed is None and o in need and o.name not in waiting:
                continue                           # replaced while reading; the next pass sees the new version
            if is_manifest:
                computed = computed or o.md5 or (self.storage.md5(self.incoming, o.name, o.generation)
                                                 if o.size <= manifests.MAX_MANIFEST_BYTES else None)
                state = "verified" if computed else "landed"
            elif vendor_md5 is None:
                state = "unlisted"
            elif computed is None:
                state = "landed"                   # a hash job is reading it
            else:
                state = "verified" if computed == vendor_md5 else "mismatch"
            row = {"incoming_path": path, "generation": o.generation, "size": o.size, "state": state,
                   "is_reads": bool(READS.search(path)) and not is_manifest, "computed_md5": computed,
                   "vendor_md5": vendor_md5, "manifest_path": mpath}
            if not same or any(k.get(f) != row[f] for f in ("state", "computed_md5", "vendor_md5", "manifest_path")):
                updates[path] = row
            if state == "mismatch":
                out.tasks += self._task("file_mismatch", {"type": "delivery_file", "id": f"{did}/{path}"},
                                        _key("file_mismatch", did, _path_hash(path)))

        if pending.failed:
            out.tasks += self._task("checksum_failed", {"type": "delivery", "id": did}, _key("checksum_failed", did))
        out.hashing = len(pending.started) + len(pending.running)

        if updates:
            self.lims.put_files(did, list(updates.values()))
            for path, row in updates.items():
                known[path] = {**known.get(path, {}), **row}

        out.state = self._delivery_state(did, vfolder, detail, listed, manifest_paths, known, objs, unverified,
                                         bool(updates), out)
        self._hold(objs.values(), out.state == "awaiting_association")
        return out

    def _hold(self, objs, held: bool) -> None:
        """A complete delivery is frozen until it is confirmed; one still receiving stays the vendor's to change."""
        for o in objs:
            if o.held != held:
                self.storage.set_hold(self.incoming, o.name, o.generation, held)

    # ------------------------------------------------------------------ after confirmation

    def _copy_confirmed(self, did: str, objs: dict[str, ObjectInfo]) -> Outcome:
        """Copy each file confirmation named into the data bucket under that name, check the copy, record it, then
        delete the incoming object. Also finishes a pass that stopped after copying, and re-copies a file that a
        re-confirmation renamed (the earlier copy stays: nothing is deleted from the data bucket)."""
        detail = self.lims.delivery_detail(did)
        out = Outcome(did, detail["state"])
        leftovers = []
        for f in sorted(detail["files"], key=lambda f: f["incoming_path"]):
            path, o = f["incoming_path"], objs.get(f["incoming_path"])
            name = f.get("data_name")
            if name is None:                       # reads that belong to no library, or copied before 2026-12-16
                if o is not None:
                    if o.held:
                        self.storage.set_hold(self.incoming, o.name, o.generation, False)
                    if not f.get("discarded_at"):
                        leftovers.append(path)
                    elif not self._due(f.get("discard_after")):
                        pass                       # discarded, in its grace period: a person may still keep it
                    elif o.generation == f["generation"]:
                        self.storage.delete_generation(self.incoming, o.name, o.generation)
                        out.discarded.append(path)
                    else:
                        log.warning("%s: %s was discarded, but the object was replaced since; left alone", did, path)
                continue
            dest = f"deliveries/{did}/{name}"
            uri = f"gs://{self.data}/{dest}"
            if not (f["state"] == "promoted" and f.get("data_uri") == uri):
                if not self._copy_one(did, f, o, dest, uri, out):
                    continue
            if o is not None and o.generation == f["generation"]:
                if o.held:
                    self.storage.set_hold(self.incoming, o.name, o.generation, False)
                self.storage.delete_generation(self.incoming, o.name, o.generation)
        if leftovers:
            out.tasks += self._task("files_not_kept", {"type": "delivery", "id": did}, _key("files_not_kept", did))
            out.note = f"{len(leftovers)} file(s) left in incoming"
        return out

    def _copy_one(self, did, f, o: ObjectInfo | None, dest, uri, out: Outcome) -> bool:
        path = f["incoming_path"]
        if o is not None and o.generation == f["generation"]:
            src = (self.incoming, o.name, o)
        elif o is None and f["state"] == "promoted" and f.get("data_uri"):
            bucket, _, name = f["data_uri"][5:].partition("/")
            info = self.storage.stat(bucket, name)
            src = (bucket, name, info) if info else None
        else:
            src = None
        if src is None:
            info = self.storage.stat(self.data, dest)      # a pass that stopped after copying
            if info is None or info.size != f["size"]:
                out.tasks += self._task("promotion_failed", {"type": "delivery_file", "id": f"{did}/{path}"},
                                        _key("promotion_failed", did, _path_hash(path)))
                return False
            copy = info
        else:
            bucket, name, info = src
            try:
                copy = self.storage.copy_if_live(bucket, name, info.generation, self.data, dest)
            except SourceChanged:
                out.tasks += self._task("promotion_failed", {"type": "delivery_file", "id": f"{did}/{path}"},
                                        _key("promotion_failed", did, _path_hash(path)))
                return False
            if copy.size != info.size or (info.crc32c and copy.crc32c and copy.crc32c != info.crc32c):
                out.tasks += self._task("promotion_failed", {"type": "delivery_file", "id": f"{did}/{path}"},
                                        _key("promotion_failed", did, _path_hash(path)))
                return False
        md5 = f.get("computed_md5") or self.storage.md5(self.data, dest, copy.generation)
        self.lims.put_files(did, [{"incoming_path": path, "generation": f["generation"], "size": f["size"],
                                   "state": "promoted", "is_reads": f["is_reads"], "computed_md5": md5,
                                   "vendor_md5": f.get("vendor_md5"), "manifest_path": f.get("manifest_path"),
                                   "data_uri": uri}])
        out.promoted.append(path)
        return True

    # ------------------------------------------------------------------ pieces

    def _read_manifests(self, dfolder, objs, known):
        """({incoming_path: (md5, manifest path)}, manifest paths). A promoted manifest is read from the data bucket."""
        sources: dict[str, tuple[str, str, str]] = {}
        for path, o in objs.items():
            if manifests.is_manifest_name(path):
                sources[path] = (self.incoming, o.name, o.generation)
        for path, f in known.items():
            if path not in sources and manifests.is_manifest_name(path) and f["state"] == "promoted" and f.get("data_uri"):
                bucket, _, name = f["data_uri"][5:].partition("/")
                info = self.storage.stat(bucket, name)
                if info:
                    sources[path] = (bucket, name, info.generation)
        listed: dict[str, tuple[str, str]] = {}
        paths: set[str] = set()
        for path, (bucket, name, gen) in sorted(sources.items()):
            try:
                text = self.storage.read_text(bucket, name, gen, manifests.MAX_MANIFEST_BYTES)
            except Gone:
                continue
            entries, problems = manifests.parse(path, text)
            if not entries:
                continue                           # a file named like a manifest that is not one stays a plain file
            paths.add(path)
            for target, md5 in entries.items():
                if target.startswith(dfolder + "/") and target not in sources:
                    listed.setdefault(target, (md5, path))
            if problems:
                log.warning("manifest has %d unreadable line(s)", len(problems))
        return listed, paths

    def _missing(self, listed, known, objs) -> list[str]:
        return [p for p in listed if p not in objs and known.get(p, {}).get("state") != "promoted"]

    def _task(self, kind: str, subject: dict, key: str) -> list[str]:
        t = self.lims.open_task(kind, subject, key, DELIVERY_ROLES)
        return [t["task_id"]]

    def _due(self, ts: str | None) -> bool:
        """A discard's deadline has passed (no deadline: not due)."""
        when = _when(ts)
        return when is not None and self.clock() >= when

    def _older_than(self, ts: str | None, hours: float) -> bool:
        t = _when(ts)
        return t is not None and (self.clock() - t).total_seconds() >= hours * 3600

    def _delivery_state(self, did, vfolder, detail, listed, manifest_paths, known, objs, unverified, changed,
                        out) -> str:
        state = detail["state"]
        last = detail.get("last_upload_at") or detail.get("first_seen")
        missing = self._missing(listed, known, objs)
        files = list(known.values())
        all_ready = bool(files) and all(_ready(f, unverified) for f in files)
        t = self.s.timeouts

        if all_ready and (manifest_paths or unverified) and not missing:
            if state != "awaiting_association" or changed:   # a file added later (a sample sheet): propose again
                out.proposals = self._propose(did, vfolder)
                state = self.lims.set_delivery_state(did, "awaiting_association")["state"]
            return state
        if state == "awaiting_association":       # files arrived after the proposals: back to receiving
            state = self.lims.set_delivery_state(did, "receiving")["state"]
        if missing and self._older_than(last, t["manifest_missing_hours"]):
            if state != "incomplete":
                state = self.lims.set_delivery_state(did, "incomplete")["state"]
            out.tasks += self._task("delivery_incomplete", {"type": "delivery", "id": did}, _key("delivery_incomplete", did))
        elif state == "incomplete" and not missing:
            state = self.lims.set_delivery_state(did, "receiving")["state"]
        if not manifest_paths and not unverified and self._older_than(last, t["no_manifest_hours"]):
            out.tasks += self._task("delivery_no_manifest", {"type": "delivery", "id": did}, _key("delivery_no_manifest", did))
        unlisted = [p for p, f in known.items() if f["state"] == "unlisted"]
        if manifest_paths and unlisted and not missing and \
                all(f["state"] in ("verified", "promoted", "unlisted") or p in manifest_paths for p, f in known.items()):
            for p in unlisted:
                out.tasks += self._task("file_unlisted", {"type": "delivery_file", "id": f"{did}/{p}"},
                                        _key("file_unlisted", did, _path_hash(p)))
        return state

    # ------------------------------------------------------------------ proposals

    def _propose(self, did: str, vfolder: str) -> int:
        detail = self.lims.delivery_detail(did)
        reads = [f for f in detail["files"] if f["is_reads"] and not f["ignored"]]
        if not reads:
            self.lims.put_proposals(did, [])
            return 0
        open_libs = [lib for lib in self.lims.libraries(["submitted", "proposed"])
                     if lib["state"] == "submitted" or lib["delivery_id"] == did]
        sheet = self._sheet(detail, vfolder, [f["incoming_path"] for f in reads])
        with_data = self.lims.libraries(list(HAS_DATA))
        proposals = propose(reads, open_libs, {t["code"]: t for t in contracts.library_types()}, sheet, with_data)
        self.lims.put_proposals(did, proposals)
        return len(proposals)


    def _sheet(self, detail: dict, vfolder: str, paths: list[str]) -> dict[str, "samplesheets.Entry"]:
        """Read files the delivery's verified sample sheets map to output IDs."""
        entries = []
        for f in detail["files"]:
            if not samplesheets.is_sheet_name(f["incoming_path"]) or not _ready(f, bool(detail["unverified"])):
                continue
            if f["state"] == "promoted" and f.get("data_uri"):
                bucket, _, name = f["data_uri"][5:].partition("/")
                info = self.storage.stat(bucket, name)
                gen = info.generation if info else None
            else:
                bucket, name, gen = self.incoming, f"{vfolder}/{f['incoming_path']}", f["generation"]
            if gen is None:
                continue
            try:
                text = self.storage.read_text(bucket, name, gen, samplesheets.MAX_SHEET_BYTES)
            except Gone:
                continue
            found, problems = samplesheets.parse(f["incoming_path"], text)
            entries += found
            if problems:
                log.warning("sample sheet has %d unusable row(s)", len(problems))
        if not entries:
            return {}
        out, problems = samplesheets.assign(paths, entries)
        if problems:
            log.warning("sample sheets disagree about %d file(s); left for the person confirming", len(problems))
        return out


def _ready(f: dict, unverified: bool) -> bool:
    """Verified (or, in a delivery a person closed unverified, checksummed): the LIMS's own rule."""
    return f["state"] in ("verified", "promoted") or (unverified and f["state"] == "unlisted"
                                                      and f.get("computed_md5") is not None)


# ---------------------------------------------------------------------- matching (pure)

_EXT = re.compile(r"\.(fastq|fq)(\.(gz|bz2|zst))?$|\.(bam|cram|pod5|fast5)$", re.I)


def file_kind(paths: list[str]) -> str:
    low = [p.lower() for p in paths]
    if all(re.search(r"\.(fastq|fq)(\.\w+)?$", p) for p in low):
        return "paired_fastq" if len(paths) >= 2 else "fastq"
    if any(p.endswith(".cram") for p in low):
        return "cram"
    if any(p.endswith((".pod5", ".fast5")) for p in low):
        return "signal"
    return "bam"


def stem(path: str) -> str:
    """The name shared by a library's read files: extension, read, lane and sample-number parts removed."""
    s = _EXT.sub("", posixpath.basename(path))
    s = re.sub(r"[._-]\d{3}$", "", s)
    s = re.sub(r"[._-][RI][12]$", "", s, flags=re.I)
    s = re.sub(r"[._-][12]$", "", s)
    s = re.sub(r"[._-]L\d{3}$", "", s)
    s = re.sub(r"[._-]S\d+$", "", s)
    return posixpath.join(posixpath.dirname(path), s)


HAS_DATA = ("confirmed", "qc_running", "eligible", "blocked")


def propose(reads: list[dict], open_libs: list[dict], types: dict[str, dict], sheet: dict | None = None,
            with_data: list[dict] | None = None) -> list[dict]:
    """Group reads files into libraries and match each group to a submitted library when the evidence
    is exact: an output ID in the path or given by a sample sheet, or a LIMS number with exactly one
    submitted library of a compatible platform. An output ID whose data already arrived means the facility
    sequenced that library again: the group is proposed as a top-up of it (the LIMS issues a new output ID).
    Unsure fields stay null for the person confirming."""
    sheet = sheet or {}
    delivered = {lib["output_id"]: lib for lib in with_data or [] if lib.get("output_id")}
    groups: dict[str, list[str]] = {}
    from_sheet: dict[str, list] = {}
    for f in sorted(reads, key=lambda f: f["incoming_path"]):
        path = f["incoming_path"]
        ids = OUTPUT_ID.findall(path)
        e = sheet.get(path)
        if ids and e is not None and e.output_id != ids[-1]:
            key = f"stem:{stem(path)}"             # the name and the sheet disagree: a person decides
        elif ids:
            key = f"oid:{ids[-1]}"
        elif e is not None:
            key = f"oid:{e.output_id}"
            from_sheet.setdefault(key, []).append(e)
        else:
            key = f"stem:{stem(path)}"
        groups.setdefault(key, []).append(path)

    by_output = {lib["output_id"]: lib for lib in open_libs if lib.get("output_id")}
    by_tube: dict[str, list[dict]] = {}
    for lib in open_libs:
        for n in {lib.get("submitted_tube"), lib.get("lims_number")} - {None}:
            by_tube.setdefault(n, []).append(lib)
    taken: set[int] = set()
    out = []
    # Output IDs are exact, so they claim their libraries before any LIMS-number match is weighed.
    for key, paths in sorted(groups.items(), key=lambda kv: (not kv[0].startswith("oid:"), kv[0])):
        prop = {"files": paths, "lims_number": None, "library_type": None, "evidence": "none"}
        if key.startswith("oid:"):
            oid = key[4:]
            prop["evidence"] = "sample_sheet" if key in from_sheet else "output_id"
            lib = by_output.get(oid)
            if lib and not _sheet_agrees(lib, from_sheet.get(key, [])):
                prop["evidence"] = "none"            # the sheet's tube or type contradicts the library: a person decides
                out.append(prop)
                continue
            if lib and lib["library_id"] not in taken:
                prop["library_id"] = lib["library_id"]
                taken.add(lib["library_id"])
            elif lib is None and oid in delivered:
                prop["topup_of"] = delivered[oid].get("topup_of") or delivered[oid]["library_id"]
            else:
                prop["output_id"] = oid           # a new library carrying an output ID the LIMS does not know
            out.append(prop)
            continue
        numbers = [n for n in dict.fromkeys(LIMS_NUMBER.findall("/".join(paths))) if n in by_tube]
        if len(numbers) == 1:
            n = numbers[0]
            prop["evidence"] = "lims_number"
            kind = file_kind(paths)
            fits = [lib for lib in by_tube[n] if lib["library_id"] not in taken
                    and types.get(lib["library_type"], {}).get("platform") in PLATFORM_OF_KIND[kind]]
            if len(fits) == 1:
                prop["library_id"] = fits[0]["library_id"]
                taken.add(fits[0]["library_id"])
            else:
                prop["lims_number"] = n
        out.append(prop)
    return out


def _sheet_agrees(lib: dict, entries: list) -> bool:
    for e in entries:
        if e.library_type and e.library_type != lib.get("library_type"):
            return False
        if e.lims_number and e.lims_number not in {lib.get("lims_number"), lib.get("submitted_tube")}:
            return False
    return True
