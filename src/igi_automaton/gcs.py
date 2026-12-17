"""gs:// URIs for the runner and the worker's run handling: read and write small JSON files, list a
prefix, copy within Cloud Storage. FakeGcs keeps everything in memory for tests."""
from __future__ import annotations

import base64
import hashlib
import json
from dataclasses import dataclass
from typing import Any


def split(uri: str) -> tuple[str, str]:
    if not uri.startswith("gs://"):
        raise ValueError("not a gs:// URI")
    bucket, _, name = uri[5:].partition("/")
    if not bucket:
        raise ValueError("no bucket in the URI")
    return bucket, name


def join(prefix: str, *parts: str) -> str:
    out = prefix.rstrip("/")
    for p in parts:
        out += "/" + p.strip("/")
    return out


@dataclass
class Obj:
    uri: str
    size: int
    md5: str | None          # hex; None for composite objects


class Gcs:
    def __init__(self, client=None):
        if client is None:
            from google.cloud import storage
            client = storage.Client()
        self._c = client

    def _blob(self, uri):
        b, n = split(uri)
        return self._c.bucket(b).blob(n)

    def read_text(self, uri: str) -> str | None:
        from google.api_core.exceptions import NotFound
        try:
            return self._blob(uri).download_as_text()
        except NotFound:
            return None

    def write_text(self, uri: str, text: str, content_type: str = "text/plain") -> None:
        self._blob(uri).upload_from_string(text, content_type=content_type)

    def read_json(self, uri: str) -> Any:
        t = self.read_text(uri)
        return None if t is None else json.loads(t)

    def write_json(self, uri: str, data: Any) -> None:
        self.write_text(uri, json.dumps(data, indent=1, sort_keys=True) + "\n", "application/json")

    def read_bytes(self, uri: str) -> bytes | None:
        from google.api_core.exceptions import NotFound
        try:
            return self._blob(uri).download_as_bytes()
        except NotFound:
            return None

    def write_bytes(self, uri: str, data: bytes, content_type: str = "application/octet-stream") -> None:
        self._blob(uri).upload_from_string(data, content_type=content_type)

    def list(self, prefix: str) -> list[Obj]:
        b, n = split(prefix)
        out = []
        for blob in self._c.list_blobs(b, prefix=n):
            if blob.name.endswith("/"):
                continue
            md5 = base64.b64decode(blob.md5_hash).hex() if blob.md5_hash else None
            out.append(Obj(f"gs://{b}/{blob.name}", blob.size or 0, md5))
        return out

    def copy(self, src: str, dst: str) -> Obj:
        """Server-side copy (rewrite, so large and cross-location objects work)."""
        sb, sn = split(src)
        db, dn = split(dst)
        dst_blob = self._c.bucket(db).blob(dn)
        token = None
        while True:
            token, _, _ = dst_blob.rewrite(self._c.bucket(sb).blob(sn), token=token)
            if token is None:
                break
        dst_blob.reload()
        md5 = base64.b64decode(dst_blob.md5_hash).hex() if dst_blob.md5_hash else None
        return Obj(dst, dst_blob.size or 0, md5)

    def md5(self, uri: str) -> str:
        """The object's MD5, computed by streaming when Cloud Storage has none (composite objects)."""
        blob = self._blob(uri)
        blob.reload()
        if blob.md5_hash:
            return base64.b64decode(blob.md5_hash).hex()
        h = hashlib.md5()
        with blob.open("rb") as f:
            for chunk in iter(lambda: f.read(8 << 20), b""):
                h.update(chunk)
        return h.hexdigest()


class FakeGcs:
    def __init__(self):
        self.objects: dict[str, bytes] = {}

    def read_text(self, uri):
        d = self.objects.get(uri)
        return None if d is None else d.decode()

    def write_text(self, uri, text, content_type="text/plain"):
        split(uri)
        self.objects[uri] = text.encode()

    def read_json(self, uri):
        t = self.read_text(uri)
        return None if t is None else json.loads(t)

    def read_bytes(self, uri):
        return self.objects.get(uri)

    def write_bytes(self, uri, data, content_type="application/octet-stream"):
        split(uri)
        self.objects[uri] = bytes(data)

    def write_json(self, uri, data):
        self.write_text(uri, json.dumps(data, indent=1, sort_keys=True) + "\n")

    def list(self, prefix):
        return [Obj(u, len(d), hashlib.md5(d).hexdigest()) for u, d in sorted(self.objects.items()) if u.startswith(prefix)]

    def copy(self, src, dst):
        if src not in self.objects:
            raise FileNotFoundError(src)
        self.objects[dst] = self.objects[src]
        return Obj(dst, len(self.objects[dst]), hashlib.md5(self.objects[dst]).hexdigest())

    def md5(self, uri):
        return hashlib.md5(self.objects[uri]).hexdigest()
