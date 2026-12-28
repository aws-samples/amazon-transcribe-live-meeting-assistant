# Copyright (c) 2025 Amazon.com
# This file is licensed under the MIT-0 License.
# See the LICENSE file in the project root for full license information.
"""The local deployment's stand-in for the Amazon S3 objects its functions write.

The stack's functions keep a few files in S3 beside the meeting record: the
summary writes the meeting's transcript and summary documents, and reads them
back. A local deployment keeps them as files under its state directory, one
directory per bucket, each object a file named by its key (percent-encoded, so
a key can never name a path outside its bucket's directory).

``handlers()`` answers boto3's ``PutObject``, ``GetObject``, ``HeadObject``,
``DeleteObject`` and ``ListObjectsV2`` from those files (``aws_guard``), with
the responses and errors S3 gives, including ``IfNoneMatch="*"`` on a put.
Nothing else of S3 is served; presigned URLs, which a browser would fetch, are
not available.
"""

from __future__ import annotations

import hashlib
import io
import threading
from datetime import datetime, timezone
from pathlib import Path
from urllib.parse import quote, unquote


def _error(code: str, message: str, status: int, operation: str) -> Exception:
    from botocore.exceptions import ClientError  # noqa: PLC0415

    return ClientError(
        {
            "Error": {"Code": code, "Message": message},
            "ResponseMetadata": {"HTTPStatusCode": status},
        },
        operation,
    )


def _name(part: str) -> str:
    encoded = quote(part, safe="")
    if encoded in ("", ".", ".."):
        raise ValueError(f"{part!r} cannot name a local object")
    return encoded


class LocalObjectStore:
    """Objects as files under ``root`` (see the module docstring)."""

    def __init__(self, root: Path) -> None:
        self.root = Path(root)
        self.root.mkdir(mode=0o700, parents=True, exist_ok=True)
        self._lock = threading.Lock()

    def _path(self, bucket: str, key: str) -> Path:
        return self.root / _name(bucket) / _name(key)

    def put(self, params: dict) -> dict:
        body = params.get("Body") or b""
        if hasattr(body, "read"):
            body = body.read()
        if isinstance(body, str):
            body = body.encode("utf-8")
        path = self._path(params["Bucket"], params["Key"])
        with self._lock:
            if params.get("IfNoneMatch") == "*" and path.exists():
                raise _error(
                    "PreconditionFailed",
                    "At least one of the pre-conditions you specified did not hold",
                    412,
                    "PutObject",
                )
            path.parent.mkdir(mode=0o700, exist_ok=True)
            temporary = path.with_name(path.name + ".tmp")
            temporary.write_bytes(bytes(body))
            temporary.replace(path)
        return {"ETag": f'"{hashlib.md5(bytes(body)).hexdigest()}"'}  # noqa: S324 - S3's ETag, not security

    def _existing(self, params: dict, operation: str) -> Path:
        path = self._path(params["Bucket"], params["Key"])
        if not path.is_file():
            code = "404" if operation == "HeadObject" else "NoSuchKey"
            raise _error(code, "The specified key does not exist.", 404, operation)
        return path

    def _metadata(self, path: Path) -> dict:
        data = path.read_bytes()
        return {
            "ContentLength": len(data),
            "ETag": f'"{hashlib.md5(data).hexdigest()}"',  # noqa: S324
            "LastModified": datetime.fromtimestamp(path.stat().st_mtime, tz=timezone.utc),
        }

    def get(self, params: dict) -> dict:
        from botocore.response import StreamingBody  # noqa: PLC0415

        path = self._existing(params, "GetObject")
        data = path.read_bytes()
        return {**self._metadata(path), "Body": StreamingBody(io.BytesIO(data), len(data))}

    def head(self, params: dict) -> dict:
        return self._metadata(self._existing(params, "HeadObject"))

    def delete(self, params: dict) -> dict:
        path = self._path(params["Bucket"], params["Key"])
        with self._lock:
            path.unlink(missing_ok=True)
        return {}

    def list(self, params: dict) -> dict:
        directory = self.root / _name(params["Bucket"])
        prefix = params.get("Prefix") or ""
        keys = sorted(
            unquote(p.name)
            for p in (directory.iterdir() if directory.is_dir() else [])
            if p.is_file() and not p.name.endswith(".tmp")
        )
        keys = [k for k in keys if k.startswith(prefix)]
        limit = int(params.get("MaxKeys") or 1000)
        contents = [{"Key": k, **self._metadata(directory / _name(k))} for k in keys[:limit]]
        contents = [{k: v for k, v in c.items() if k != "Body"} for c in contents]
        return {
            "Contents": contents,
            "KeyCount": len(contents),
            "IsTruncated": len(keys) > limit,
            "Prefix": prefix,
        }

    def handlers(self) -> dict:
        return {
            ("s3", "PutObject"): self.put,
            ("s3", "GetObject"): self.get,
            ("s3", "HeadObject"): self.head,
            ("s3", "DeleteObject"): self.delete,
            ("s3", "ListObjectsV2"): self.list,
        }


__all__ = ["LocalObjectStore"]
