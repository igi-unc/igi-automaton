"""Cloud Storage operations the worker needs, behind a small interface so tests use a fake.

Every operation names an object generation: the worker verifies and promotes exactly the version
it read (build spec, Delivery completeness).
"""
from __future__ import annotations

import base64
import hashlib
import itertools
from dataclasses import dataclass
from typing import Iterable, Protocol

CHUNK = 8 * 1024 * 1024


class Gone(Exception):
    """The named generation no longer exists."""


class SourceChanged(Exception):
    """The generation to copy is no longer the live version."""


@dataclass(frozen=True)
class ObjectInfo:
    name: str
    generation: str
    size: int
    crc32c: str | None
    md5: str | None = None                   # hex, as Cloud Storage stores it; None for composite objects
    held: bool = False                       # a temporary hold: no one can delete or replace it until released


class Storage(Protocol):
    def list(self, bucket: str, prefix: str = "") -> list[ObjectInfo]: ...
    def stat(self, bucket: str, name: str) -> ObjectInfo | None: ...
    def md5(self, bucket: str, name: str, generation: str) -> str: ...
    def read_text(self, bucket: str, name: str, generation: str, limit: int) -> str: ...
    def copy_if_live(self, bucket: str, name: str, generation: str, dst_bucket: str, dst_name: str) -> ObjectInfo: ...
    def delete_generation(self, bucket: str, name: str, generation: str) -> bool: ...
    def set_hold(self, bucket: str, name: str, generation: str, held: bool) -> bool: ...


class GcsStorage:
    def __init__(self, client=None):
        from google.cloud import storage
        self.client = client or storage.Client()

    @staticmethod
    def _info(b) -> ObjectInfo:
        md5 = base64.b64decode(b.md5_hash).hex() if b.md5_hash else None
        return ObjectInfo(b.name, str(b.generation), int(b.size or 0), b.crc32c, md5, bool(b.temporary_hold))

    def list(self, bucket, prefix=""):
        return [self._info(b) for b in self.client.list_blobs(bucket, prefix=prefix)]

    def stat(self, bucket, name):
        b = self.client.bucket(bucket).get_blob(name)
        return self._info(b) if b else None

    def _blob(self, bucket, name, generation):
        return self.client.bucket(bucket).blob(name, generation=int(generation))

    def md5(self, bucket, name, generation):
        """The generation's MD5: Cloud Storage's own when it has one, else computed by reading the object
        (composite objects, such as parallel uploads, carry none). Callers keep large reads out of the tick."""
        from google.api_core.exceptions import NotFound
        h = hashlib.md5()
        try:
            blob = self._blob(bucket, name, generation)
            blob.reload()
            if blob.md5_hash:
                return base64.b64decode(blob.md5_hash).hex()
            with self._blob(bucket, name, generation).open("rb", chunk_size=CHUNK) as f:
                for chunk in iter(lambda: f.read(CHUNK), b""):
                    h.update(chunk)
        except NotFound:
            raise Gone(name)
        return h.hexdigest()

    def read_text(self, bucket, name, generation, limit):
        from google.api_core.exceptions import NotFound
        try:
            data = self._blob(bucket, name, generation).download_as_bytes(start=0, end=limit)
        except NotFound:
            raise Gone(name)
        return data.decode("utf-8", errors="replace")

    def copy_if_live(self, bucket, name, generation, dst_bucket, dst_name):
        from google.api_core.exceptions import NotFound, PreconditionFailed
        src = self.client.bucket(bucket).blob(name)
        dst = self.client.bucket(dst_bucket).blob(dst_name)
        token = None
        try:
            while True:
                token, _, _ = dst.rewrite(src, token=token, if_generation_match=0,
                                          if_source_generation_match=int(generation))
                if token is None:
                    break
        except (PreconditionFailed, NotFound):
            existing = self.stat(dst_bucket, dst_name)
            if existing is not None:
                return existing                    # copied before; the caller compares it
            raise SourceChanged(name)
        return self.stat(dst_bucket, dst_name)

    def delete_generation(self, bucket, name, generation):
        from google.api_core.exceptions import NotFound, PreconditionFailed
        try:
            self.client.bucket(bucket).blob(name).delete(if_generation_match=int(generation))
            return True
        except (NotFound, PreconditionFailed):
            return False

    def set_hold(self, bucket, name, generation, held):
        """Place or release a temporary hold on exactly this generation. False when it is no longer the live one."""
        from google.api_core.exceptions import NotFound, PreconditionFailed
        blob = self.client.bucket(bucket).blob(name)
        blob.temporary_hold = held
        try:
            blob.patch(if_generation_match=int(generation))
            return True
        except (NotFound, PreconditionFailed):
            return False


def crc32c_b64(data: bytes) -> str:
    """Cloud Storage's base64 CRC32C, computed in pure Python (tests only)."""
    crc = 0xFFFFFFFF
    for byte in data:
        crc ^= byte
        for _ in range(8):
            crc = (crc >> 1) ^ (0x82F63B78 if crc & 1 else 0)
    return base64.b64encode((crc ^ 0xFFFFFFFF).to_bytes(4, "big")).decode()


class FakeStorage:
    """In-memory buckets with generations, for tests and the local vendor simulator."""

    def __init__(self):
        self.live: dict[tuple[str, str], tuple[str, bytes]] = {}
        self.versions: dict[tuple[str, str, str], bytes] = {}
        self._gen = itertools.count(1_700_000_000_000_001)
        self.calls: list[tuple] = []
        self.before_copy = None                  # hook: called (bucket, name) just before a copy
        self.composite: set[tuple[str, str, str]] = set()     # generations stored without an MD5
        self.streamed: list[tuple[str, str, str]] = []        # md5 calls that had to read the data
        self.held: set[tuple[str, str]] = set()               # live objects under a temporary hold

    class Held(Exception):
        """Cloud Storage refuses to delete or replace an object under a hold (HTTP 403)."""

    def put(self, bucket: str, name: str, data: bytes, composite: bool = False) -> str:
        if (bucket, name) in self.held:
            raise FakeStorage.Held(name)
        gen = str(next(self._gen))
        self.live[(bucket, name)] = (gen, data)
        self.versions[(bucket, name, gen)] = data
        if composite:
            self.composite.add((bucket, name, gen))
        return gen

    def remove(self, bucket: str, name: str) -> None:
        if (bucket, name) in self.held:
            raise FakeStorage.Held(name)
        self.live.pop((bucket, name), None)

    def data(self, bucket: str, name: str) -> bytes | None:
        v = self.live.get((bucket, name))
        return v[1] if v else None

    def names(self, bucket: str, prefix: str = "") -> list[str]:
        return sorted(n for (b, n) in self.live if b == bucket and n.startswith(prefix))

    def _info(self, bucket, name) -> ObjectInfo:
        gen, data = self.live[(bucket, name)]
        md5 = None if (bucket, name, gen) in self.composite else hashlib.md5(data).hexdigest()
        return ObjectInfo(name, gen, len(data), crc32c_b64(data), md5, (bucket, name) in self.held)

    def list(self, bucket, prefix=""):
        return [self._info(bucket, n) for n in self.names(bucket, prefix)]

    def stat(self, bucket, name):
        return self._info(bucket, name) if (bucket, name) in self.live else None

    def md5(self, bucket, name, generation):
        self.calls.append(("md5", bucket, name, generation))
        data = self.versions.get((bucket, name, generation))
        if data is None:
            raise Gone(name)
        if (bucket, name, generation) in self.composite:
            self.streamed.append((bucket, name, generation))
        return hashlib.md5(data).hexdigest()

    def read_text(self, bucket, name, generation, limit):
        data = self.versions.get((bucket, name, generation))
        if data is None:
            raise Gone(name)
        return data[:limit].decode("utf-8", errors="replace")

    def copy_if_live(self, bucket, name, generation, dst_bucket, dst_name):
        if self.before_copy:
            self.before_copy(bucket, name)
        self.calls.append(("copy", bucket, name, generation, dst_bucket, dst_name))
        if (dst_bucket, dst_name) in self.live:
            return self._info(dst_bucket, dst_name)
        live = self.live.get((bucket, name))
        if live is None or live[0] != generation:
            raise SourceChanged(name)
        self.put(dst_bucket, dst_name, live[1], composite=(bucket, name, generation) in self.composite)
        return self._info(dst_bucket, dst_name)

    def delete_generation(self, bucket, name, generation):
        self.calls.append(("delete", bucket, name, generation))
        live = self.live.get((bucket, name))
        if live is None or live[0] != generation:
            return False
        if (bucket, name) in self.held:
            raise FakeStorage.Held(name)
        del self.live[(bucket, name)]
        return True

    def set_hold(self, bucket, name, generation, held):
        self.calls.append(("hold" if held else "release", bucket, name, generation))
        live = self.live.get((bucket, name))
        if live is None or live[0] != generation:
            return False
        (self.held.add if held else self.held.discard)((bucket, name))
        return True

    def count(self, op: str) -> int:
        return sum(1 for c in self.calls if c[0] == op)


def info_from(objs: Iterable[ObjectInfo]) -> dict[str, ObjectInfo]:
    return {o.name: o for o in objs}
