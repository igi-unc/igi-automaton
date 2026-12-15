"""Checksums of uploads that Cloud Storage stores without an MD5.

Cloud Storage keeps an MD5 for every object uploaded in one piece. Objects assembled from parts
(``gcloud storage cp`` and ``gsutil`` upload large files in parallel parts by default) carry only a
CRC32C, and the vendor's checksum file lists MD5s: the object must be read to compare. A small one
is read in the tick; a large one is hashed by a Batch job (hasher.py), which may take longer than
the worker's request limit. The job writes a record to the data bucket, keyed by object and
generation, and the next tick reads it:

    gs://<data bucket>/checksums/<bucket>/<object name>.g<generation>.json   {"md5", "size", "generation"}

Vendors cannot write to the data bucket, so a record is the worker's own measurement. Records are
never deleted (the data bucket is create-only); a replaced upload is a new generation and a new record.
"""
from __future__ import annotations

import hashlib
import json
import logging
import os
import re
from dataclasses import dataclass, field

from . import batch as B
from .settings import Settings
from .storage import Gone, ObjectInfo, Storage

log = logging.getLogger("igi.checksums")

RECORD_PREFIX = "checksums/"
INLINE_MAX_BYTES = 1 << 30           # read in the tick when no larger than this ...
INLINE_BUDGET_BYTES = 4 << 30        # ... and at most this much in one evaluation
MAX_ATTEMPTS = 3
MD5_HEX = re.compile(r"[0-9a-f]{32}")


def record_name(bucket: str, name: str, generation: str) -> str:
    return f"{RECORD_PREFIX}{bucket}/{name}.g{generation}.json"


def job_id(bucket: str, name: str, generation: str, attempt: int) -> str:
    """igi-md5-<16 hex>-<attempt>: Batch ids are lowercase and at most 63 characters; names never appear."""
    h = hashlib.sha1(f"{bucket}/{name}#{generation}".encode()).hexdigest()[:16]
    return f"igi-md5-{h}-{attempt}"


@dataclass
class Pending:
    """What one evaluation left to a hash job."""
    started: list[str] = field(default_factory=list)
    running: list[str] = field(default_factory=list)
    failed: list[str] = field(default_factory=list)     # object names whose every attempt ended without a record


class Checksums:
    def __init__(self, settings: Settings, storage: Storage, batch=None):
        self.s, self.storage, self.batch = settings, storage, batch
        self.data = settings.buckets["data"]
        cfg = settings.environment.get("checksums") or {}
        self.inline_max = int(cfg.get("inline_max_bytes", INLINE_MAX_BYTES))
        self.inline_budget = int(cfg.get("inline_budget_bytes", INLINE_BUDGET_BYTES))

    def recorded(self, bucket: str, o: ObjectInfo) -> str | None:
        """The MD5 without reading the object: Cloud Storage's own, else a hash job's record."""
        if o.md5:
            return o.md5
        rname = record_name(bucket, o.name, o.generation)
        info = self.storage.stat(self.data, rname)
        if info is None:
            return None
        try:
            rec = json.loads(self.storage.read_text(self.data, rname, info.generation, 4096))
        except (Gone, ValueError):
            return None
        md5 = rec.get("md5") if isinstance(rec, dict) else None
        if not (isinstance(md5, str) and MD5_HEX.fullmatch(md5)) or str(rec.get("generation")) != o.generation \
                or rec.get("size") != o.size:
            log.warning("ignoring a checksum record that does not describe its object")
            return None
        return md5

    def compute(self, bucket: str, objs: list[ObjectInfo], delivery_id: str) -> tuple[dict[str, str], Pending]:
        """({object name: md5} for what is known now, what was left to hash jobs). Raises nothing for a replaced
        object: it is left out, and the next pass sees the new generation."""
        known: dict[str, str] = {}
        pending = Pending()
        budget = self.inline_budget
        for o in sorted(objs, key=lambda o: o.size):
            md5 = self.recorded(bucket, o)
            if md5 is None and o.size <= self.inline_max and o.size <= budget:
                try:
                    md5 = self.storage.md5(bucket, o.name, o.generation)
                except Gone:
                    continue
                budget -= o.size
            if md5 is not None:
                known[o.name] = md5
                continue
            self._job(bucket, o, delivery_id, pending)
        return known, pending

    def _job(self, bucket: str, o: ObjectInfo, delivery_id: str, pending: Pending) -> None:
        if self.batch is None:
            pending.failed.append(o.name)
            return
        for attempt in range(1, MAX_ATTEMPTS + 1):
            jid = job_id(bucket, o.name, o.generation, attempt)
            state = self.batch.state(jid)
            if state == B.GONE:
                self.batch.create(self.hash_job(jid, bucket, o, delivery_id))
                pending.started.append(o.name)
                return
            if state not in (B.SUCCEEDED, B.FAILED):
                pending.running.append(o.name)
                return
            # ended without a record (or the record was unreadable): the next attempt
        pending.failed.append(o.name)

    def hash_job(self, jid: str, bucket: str, o: ObjectInfo, delivery_id: str) -> B.HeadJob:
        env = self.s.environment
        bt = env.get("batch") or {}
        cfg = env.get("checksums") or {}
        image = (env.get("images") or {}).get("worker")
        if not image:
            raise ValueError("no worker image in the environment file")
        return B.HeadJob(
            job_id=jid, image=image, args=["python", "-m", "igi_automaton.worker.hasher"],
            env={"IGI_HASH_SOURCE": f"gs://{bucket}/{o.name}", "IGI_HASH_GENERATION": o.generation,
                 "IGI_HASH_RECORD": f"gs://{self.data}/{record_name(bucket, o.name, o.generation)}"},
            labels={"app": "igi-automaton", "component": "hasher", "igi-delivery": delivery_id},
            machine_type=cfg.get("machine_type", "e2-standard-4"), network=bt.get("network"),
            subnetwork=bt.get("subnetwork"), private=bt.get("use_private_address", True),
            service_account=cfg.get("service_account") or os.environ.get("IGI_HASHER_SERVICE_ACCOUNT") or None,
            max_run_hours=int(cfg.get("max_run_hours", 12)), cpu_milli=2000, memory_mib=2048, boot_disk_gb=30)
