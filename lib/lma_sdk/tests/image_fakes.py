# Copyright (c) 2025 Amazon.com
# This file is licensed under the MIT-0 License.
"""In-memory ECR and S3 fakes and a synthetic OCI layout, for the image tests."""

import hashlib
import io
import json
import threading

from botocore.exceptions import ClientError

ACCOUNT = "123456789012"
REGION = "us-west-2"
REPO_NAME = "lma-test-repo"
REPO_URI = f"{ACCOUNT}.dkr.ecr.{REGION}.amazonaws.com/{REPO_NAME}"
OCI = "application/vnd.oci.image.manifest.v1+json"
CONFIG_TYPE = "application/vnd.oci.image.config.v1+json"
LAYER_TYPE = "application/vnd.oci.image.layer.v1.tar+gzip"


def sha(data: bytes) -> str:
    return "sha256:" + hashlib.sha256(data).hexdigest()


def manifest_for(config: bytes, layers):
    return json.dumps(
        {
            "schemaVersion": 2,
            "mediaType": OCI,
            "config": {"mediaType": CONFIG_TYPE, "digest": sha(config), "size": len(config)},
            "layers": [
                {"mediaType": LAYER_TYPE, "digest": sha(layer), "size": len(layer)}
                for layer in layers
            ],
        },
        sort_keys=True,
    ).encode()


def image_blobs(name: str, shared: bytes = b"shared base layer " * 20):
    """``(manifest bytes, {digest: bytes})`` of one small image."""
    config = json.dumps({"architecture": "amd64", "os": "linux", "name": name}).encode()
    own = f"layer of {name} ".encode() * 30
    manifest = manifest_for(config, [shared, own])
    blobs = {sha(config): config, sha(shared): shared, sha(own): own, sha(manifest): manifest}
    return manifest, blobs


def write_dir_layout(root, images):
    """Write ``images`` (``{key: (manifest, blobs)}``) as a directory layout with images.json."""
    blob_dir = root / "blobs" / "sha256"
    blob_dir.mkdir(parents=True, exist_ok=True)
    (root / "oci-layout").write_text('{"imageLayoutVersion": "1.0.0"}')
    records = []
    for key, (manifest, blobs) in images.items():
        for digest, data in blobs.items():
            (blob_dir / digest[7:]).write_bytes(data)
        records.append({"key": key, "digest": sha(manifest), "mediaType": OCI})
    (root / "images.json").write_text(json.dumps({"schemaVersion": 1, "images": records}))
    return records


def _client_error(code, message="", status=400):
    return ClientError(
        {"Error": {"Code": code, "Message": message}, "ResponseMetadata": {"HTTPStatusCode": status}},
        "Op",
    )


class FakeEcr:
    """An in-memory ECR with the checks the real one makes, safe across threads."""

    def __init__(self, part_size=100):
        self.lock = threading.Lock()
        self.part_size = part_size
        self.blobs = {}
        self.uploads = {}
        self.upload_count = 0
        self.images = {}  # digest -> (manifest bytes, set of tags)
        self.calls = []
        self.deny = set()

    def _call(self, name, kwargs):
        assert kwargs.pop("registryId") == ACCOUNT
        assert kwargs.pop("repositoryName") == REPO_NAME
        with self.lock:
            self.calls.append(name)
        if name in self.deny:
            raise _client_error("AccessDeniedException", "not authorized")

    def batch_check_layer_availability(self, **kw):
        self._call("check", kw)
        assert 1 <= len(kw["layerDigests"]) <= 100
        layers = [
            {"layerDigest": d, "layerAvailability": "AVAILABLE"}
            for d in kw["layerDigests"]
            if d in self.blobs
        ]
        return {"layers": layers, "failures": []}

    def initiate_layer_upload(self, **kw):
        self._call("initiate", kw)
        with self.lock:
            self.upload_count += 1
            upload_id = f"u{self.upload_count}"
            self.uploads[upload_id] = bytearray()
        return {"uploadId": upload_id, "partSize": self.part_size}

    def upload_layer_part(self, **kw):
        self._call("part", kw)
        buffer = self.uploads[kw["uploadId"]]
        assert kw["partFirstByte"] == len(buffer)
        buffer.extend(kw["layerPartBlob"])
        return {"lastByteReceived": kw["partLastByte"]}

    def complete_layer_upload(self, **kw):
        self._call("complete", kw)
        data = bytes(self.uploads.pop(kw["uploadId"]))
        assert sha(data) == kw["layerDigests"][0]
        with self.lock:
            self.blobs[sha(data)] = data
        return {"layerDigest": sha(data)}

    def list_images(self, **kw):
        self._call("list", kw)
        ids = []
        for digest, (_, tags) in self.images.items():
            if tags:
                ids.extend({"imageDigest": digest, "imageTag": t} for t in sorted(tags))
            else:
                ids.append({"imageDigest": digest})
        return {"imageIds": ids}

    def put_image(self, **kw):
        self._call("put", kw)
        manifest = kw["imageManifest"].encode()
        digest = sha(manifest)
        document = json.loads(manifest)
        if "manifests" in document:
            # ECR refuses an index whose manifests it does not hold.
            if any(m["digest"] not in self.images for m in document["manifests"]):
                raise _client_error("ReferencedImagesNotFoundException", "manifest missing")
        else:
            for descriptor in [document["config"]] + document["layers"]:
                assert descriptor["digest"] in self.blobs
        with self.lock:
            tags = self.images.setdefault(digest, (manifest, set()))[1]
            if kw.get("imageTag"):
                tags.add(kw["imageTag"])
        return {"image": {"imageId": {"imageDigest": digest}}}

    def describe_images(self, **kw):
        self._call("describe", kw)
        ids = []
        for image_id in kw["imageIds"]:
            if "imageTag" in image_id:
                tagged = [d for d, (_, tags) in self.images.items() if image_id["imageTag"] in tags]
                if not tagged:
                    raise _client_error("ImageNotFoundException", "not found")
                image_id = {"imageDigest": tagged[0]}
            ids.append(image_id)
        kw["imageIds"] = ids
        missing = [i for i in kw["imageIds"] if i["imageDigest"] not in self.images]
        if missing:
            raise _client_error("ImageNotFoundException", "not found")
        return {
            "imageDetails": [
                {
                    "imageDigest": i["imageDigest"],
                    "imageTags": sorted(self.images[i["imageDigest"]][1]),
                    "imageManifestMediaType": json.loads(self.images[i["imageDigest"]][0]).get(
                        "mediaType", OCI
                    ),
                }
                for i in kw["imageIds"]
            ]
        }

    def batch_get_image(self, **kw):
        self._call("get", kw)
        return {
            "images": [
                {"imageId": i, "imageManifest": self.images[i["imageDigest"]][0].decode()}
                for i in kw["imageIds"]
                if i["imageDigest"] in self.images
            ],
            "failures": [],
        }

    def batch_delete_image(self, **kw):
        self._call("delete", kw)
        deleted = []
        for image_id in kw["imageIds"]:
            if self.images.pop(image_id["imageDigest"], None) is not None:
                deleted.append({"imageDigest": image_id["imageDigest"]})
        return {"imageIds": deleted, "failures": []}

    def seed_image(self, manifest: bytes, blobs, tags=()):
        for digest, data in blobs.items():
            if digest != sha(manifest):
                self.blobs[digest] = data
        self.images[sha(manifest)] = (manifest, set(tags))


class FakeS3:
    """A dict-backed S3 client: get (with Range), head, put, upload_file."""

    def __init__(self):
        self.objects = {}  # (bucket, key) -> (bytes, metadata)
        self.calls = []

    def get_object(self, Bucket, Key, Range=None):
        self.calls.append(("get", Key))
        if (Bucket, Key) not in self.objects:
            raise _client_error("NoSuchKey", "missing", 404)
        data = self.objects[(Bucket, Key)][0]
        if Range:
            first, last = Range.split("=", 1)[1].split("-")
            data = data[int(first) : int(last) + 1]
        return {"Body": io.BytesIO(data)}

    def head_object(self, Bucket, Key):
        self.calls.append(("head", Key))
        if (Bucket, Key) not in self.objects:
            raise _client_error("404", "Not Found", 404)
        data, meta = self.objects[(Bucket, Key)]
        return {"ContentLength": len(data), "Metadata": dict(meta)}

    def put_object(self, Bucket, Key, Body, Metadata=None, **_kw):
        self.calls.append(("put", Key))
        self.objects[(Bucket, Key)] = (bytes(Body), dict(Metadata or {}))
        return {}

    def upload_file(self, Filename, Bucket, Key, ExtraArgs=None, Config=None):
        self.calls.append(("upload", Key))
        with open(Filename, "rb") as handle:
            self.objects[(Bucket, Key)] = (handle.read(), {})


def publish_to_s3(s3: FakeS3, bucket: str, layout_prefix: str, images):
    """Put ``images`` into ``s3`` as a published layout; return (manifest key, sha256, records)."""
    records = []
    for key, (manifest, blobs) in images.items():
        for digest, data in blobs.items():
            s3.objects[(bucket, f"{layout_prefix}/blobs/sha256/{digest[7:]}")] = (data, {})
        media_type = json.loads(manifest).get("mediaType") or OCI
        records.append({"key": key, "digest": sha(manifest), "mediaType": media_type})
    body = json.dumps({"schemaVersion": 1, "images": records}).encode()
    hexdigest = hashlib.sha256(body).hexdigest()
    key = f"{layout_prefix}/manifests/sha256-{hexdigest}.json"
    s3.objects[(bucket, key)] = (body, {"sha256": hexdigest})
    return key, hexdigest, records


OCI_INDEX = "application/vnd.oci.image.index.v1+json"


def soci_index_image(name: str):
    """``(index bytes, {digest: bytes})``: an image and its SOCI index, as soci convert writes."""
    image_manifest, blobs = image_blobs(name)
    ztoc = f"ztoc of {name}".encode() * 10
    empty = b"{}"
    soci_manifest = json.dumps(
        {
            "schemaVersion": 2,
            "mediaType": OCI,
            "artifactType": "application/vnd.amazon.soci.index.v2+json",
            "config": {"mediaType": "application/vnd.amazon.soci.index.v2+json", "digest": sha(empty), "size": 2},
            "layers": [{"mediaType": "application/octet-stream", "digest": sha(ztoc), "size": len(ztoc)}],
        },
        sort_keys=True,
    ).encode()
    index = json.dumps(
        {
            "schemaVersion": 2,
            "mediaType": OCI_INDEX,
            "manifests": [
                {"mediaType": OCI, "digest": sha(image_manifest), "size": len(image_manifest),
                 "platform": {"architecture": "amd64", "os": "linux"}},
                {"mediaType": OCI, "digest": sha(soci_manifest), "size": len(soci_manifest),
                 "artifactType": "application/vnd.amazon.soci.index.v2+json",
                 "platform": {"architecture": "amd64", "os": "linux"}},
            ],
        },
        sort_keys=True,
    ).encode()
    blobs.update({sha(ztoc): ztoc, sha(empty): empty, sha(soci_manifest): soci_manifest, sha(index): index})
    return index, blobs
