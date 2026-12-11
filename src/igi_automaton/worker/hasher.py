"""Hash one object generation and record its MD5 (a Batch job the worker starts; see checksums.py).

    python -m igi_automaton.worker.hasher
    IGI_HASH_SOURCE=gs://<bucket>/<name>  IGI_HASH_GENERATION=<generation>  IGI_HASH_RECORD=gs://<data bucket>/checksums/<...>.json

Exit 0 when the record exists afterwards, or when the generation is gone (replaced uploads are hashed
under their own generation). Logs carry sizes and timings, never object names.
"""
from __future__ import annotations

import base64
import hashlib
import json
import logging
import os
import sys
import time

CHUNK = 64 << 20
log = logging.getLogger("igi.hasher")


def split(uri: str) -> tuple[str, str]:
    if not uri.startswith("gs://") or "/" not in uri[5:]:
        raise ValueError("not a gs:// object URI")
    bucket, _, name = uri[5:].partition("/")
    return bucket, name


def run(client, source: str, generation: str, record: str) -> int:
    from google.api_core.exceptions import NotFound, PreconditionFailed
    sb, sn = split(source)
    rb, rn = split(record)
    out = client.bucket(rb).blob(rn)
    if out.exists():
        log.info("record exists; nothing to do")
        return 0
    blob = client.bucket(sb).blob(sn, generation=int(generation))
    try:
        blob.reload()
    except NotFound:
        log.info("the generation is gone; nothing to hash")
        return 0
    if blob.md5_hash:                       # stored after all: no need to read it
        md5 = base64.b64decode(blob.md5_hash).hex()
    else:
        h, n, t0 = hashlib.md5(), 0, time.monotonic()
        try:
            with blob.open("rb", chunk_size=CHUNK) as f:
                for chunk in iter(lambda: f.read(CHUNK), b""):
                    h.update(chunk)
                    n += len(chunk)
        except NotFound:
            log.info("the generation went away while reading")
            return 0
        md5 = h.hexdigest()
        secs = max(time.monotonic() - t0, 1e-6)
        log.info("hashed %d bytes in %.0f s (%.0f MB/s)", n, secs, n / secs / 1e6)
        if n != blob.size:
            log.error("read %d bytes of %d", n, blob.size)
            return 1
    body = json.dumps({"md5": md5, "size": blob.size, "generation": str(blob.generation)}, sort_keys=True)
    try:
        out.upload_from_string(body, content_type="application/json", if_generation_match=0)
    except PreconditionFailed:
        pass                                # another attempt wrote it first
    return 0


def main() -> int:
    logging.basicConfig(level=logging.INFO, format="%(levelname)s %(name)s %(message)s")
    from google.cloud import storage
    try:
        source, generation, record = (os.environ[k] for k in ("IGI_HASH_SOURCE", "IGI_HASH_GENERATION", "IGI_HASH_RECORD"))
    except KeyError as e:
        log.error("missing %s", e)
        return 2
    return run(storage.Client(), source, generation, record)


if __name__ == "__main__":
    sys.exit(main())
