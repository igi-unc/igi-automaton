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

CHUNK = 32 << 20                    # one ranged read
STREAMS = 12                        # reads in flight (memory: STREAMS x CHUNK)
log = logging.getLogger("igi.hasher")


def split(uri: str) -> tuple[str, str]:
    if not uri.startswith("gs://") or "/" not in uri[5:]:
        raise ValueError("not a gs:// object URI")
    bucket, _, name = uri[5:].partition("/")
    return bucket, name


def parallel_md5(blob, size: int, chunk: int = CHUNK, streams: int = STREAMS) -> tuple[str | None, int]:
    """MD5 is sequential, but reading need not be: ranged reads of the pinned generation run ahead in
    threads (at most `streams` chunks in memory) while the hash takes them in order."""
    from collections import deque
    from concurrent.futures import ThreadPoolExecutor
    from itertools import islice

    def get(start: int) -> bytes:
        return blob.download_as_bytes(start=start, end=min(start + chunk, size) - 1, checksum=None)

    h, n = hashlib.md5(), 0
    starts = iter(range(0, size, chunk))
    with ThreadPoolExecutor(streams) as pool:
        ahead = deque(pool.submit(get, s) for s in islice(starts, streams))
        while ahead:
            data = ahead.popleft().result()
            nxt = next(starts, None)
            if nxt is not None:
                ahead.append(pool.submit(get, nxt))
            h.update(data)
            n += len(data)
    if n != size:
        log.error("read %d bytes of %d", n, size)
        return None, n
    return h.hexdigest(), n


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
        t0 = time.monotonic()
        try:
            md5, n = parallel_md5(blob, blob.size)
        except NotFound:
            log.info("the generation went away while reading")
            return 0
        if md5 is None:
            return 1
        secs = max(time.monotonic() - t0, 1e-6)
        log.info("hashed %d bytes in %.0f s (%.0f MB/s)", n, secs, n / secs / 1e6)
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
