# Copyright (c) 2025 Amazon.com
# This file is licensed under the MIT-0 License.
"""The deploy-time components the image bootstrap adds to a published image."""

import gzip
import hashlib
import io
import json
import tarfile
import urllib.error

import pytest
from lma_sdk._core.image_bootstrap import components as comp
from lma_sdk._core.image_bootstrap import handler as bootstrap
from lma_sdk._core.image_bootstrap import oci_ecr

from tests.image_fakes import (
    ACCOUNT,
    OCI,
    OCI_INDEX,
    REGION,
    REPO_URI,
    FakeEcr,
    FakeS3,
    manifest_for,
    publish_to_s3,
    sha,
)

STACK_ID = f"arn:aws:cloudformation:{REGION}:{ACCOUNT}:stack/LMA-Test-VP/abc"
BUCKET = "artifacts-us-west-2"
SOCI = "application/vnd.amazon.soci.index.v2+json"


# --- fixtures: archives, a spec, a published image ---------------------------------


def tgz(entries):
    """A .tar.gz of ``entries``: (name, bytes or None for a directory, mode)."""
    buffer = io.BytesIO()
    with tarfile.open(fileobj=buffer, mode="w:gz") as out:
        for name, data, mode in entries:
            info = tarfile.TarInfo(name)
            info.mode = mode
            info.mtime = 1_700_000_000
            if data is None:
                info.type = tarfile.DIRTYPE
                out.addfile(info)
            else:
                info.size = len(data)
                out.addfile(info, io.BytesIO(data))
    return buffer.getvalue()


BROWSER_X64 = tgz([("chrome", b"x64 browser", 0o755), ("locales", None, 0o755),
                   ("locales/en-US.pak", b"strings", 0o644), ("icudtl.dat", b"icu", 0o644)])
BROWSER_ARM = tgz([("chrome", b"arm browser", 0o755), ("resources.pak", b"r", 0o644)])
NPM = tgz([("package/package.json", b'{"name":"sdk"}', 0o644),
           ("package/dist/sdk.bundle.js", b"bundle", 0o644)])


def integrity(data):
    import base64

    return "sha512-" + base64.b64encode(hashlib.sha512(data).digest()).decode()


def spec_for(browser_x64=BROWSER_X64, npm=NPM):
    return {
        "schemaVersion": 1,
        "image": "virtual-participant",
        "owner": {"uid": 1000, "gid": 1000, "user": "appuser", "group": "appuser"},
        "directories": [
            {"path": "opt", "uid": 0, "gid": 0, "mode": "0755"},
            {"path": "opt/browser", "uid": 1000, "gid": 1000, "mode": "0755"},
            {"path": "srv", "uid": 1000, "gid": 1000, "mode": "0750"},
            {"path": "srv/node_modules", "uid": 1000, "gid": 1000, "mode": "0755"},
            {"path": "srv/node_modules/@scope", "uid": 1000, "gid": 1000, "mode": "0755"},
        ],
        "components": [
            {
                "name": "browser",
                "architectures": {
                    "amd64": {"url": "https://github.com/o/r/releases/download/v1/x64.tar.gz",
                              "sha256": hashlib.sha256(browser_x64).hexdigest(),
                              "size": len(browser_x64), "path": "opt/browser/v1"},
                    "arm64": {"url": "https://github.com/o/r/releases/download/v1/arm64.tar.gz",
                              "sha256": hashlib.sha256(BROWSER_ARM).hexdigest(),
                              "size": len(BROWSER_ARM), "path": "opt/browser/v1-arm"},
                },
                "executables": ["chrome"],
            },
            {
                "name": "@scope/sdk 1.0.0",
                "url": "https://registry.npmjs.org/@scope/sdk/-/sdk-1.0.0.tgz",
                "sha256": hashlib.sha256(npm).hexdigest(),
                "size": len(npm),
                "integrity": integrity(npm),
                "path": "srv/node_modules/@scope/sdk",
                "strip": "package/",
            },
        ],
    }


class Response(io.BytesIO):
    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False


class Opener:
    """Serves URL -> bytes, counting requests; an exception value is raised."""

    def __init__(self, files):
        self.files = dict(files)
        self.requests = []

    def open(self, request, timeout=None):
        self.requests.append(request.full_url)
        value = self.files[request.full_url]
        if isinstance(value, Exception):
            raise value
        return Response(value)


def opener_for(spec_doc, overrides=None):
    files = {
        "https://github.com/o/r/releases/download/v1/x64.tar.gz": BROWSER_X64,
        "https://github.com/o/r/releases/download/v1/arm64.tar.gz": BROWSER_ARM,
        "https://registry.npmjs.org/@scope/sdk/-/sdk-1.0.0.tgz": NPM,
    }
    files.update(overrides or {})
    return Opener(files)


def soci_image(name, architecture="amd64"):
    """``(index bytes, blobs)``: an image and its SOCI index bound by annotations."""
    config = json.dumps({"architecture": architecture, "os": "linux", "created": "2026-12-01T00:00:00Z",
                         "rootfs": {"type": "layers", "diff_ids": [sha(b"d1")]},
                         "history": [{"created_by": "RUN base"}], "name": name}).encode()
    layer = f"layer of {name}".encode() * 20
    image = json.loads(manifest_for(config, [layer]))
    soci_config = b"{}"
    ztoc = f"ztoc {name}".encode() * 5
    soci = json.dumps({"schemaVersion": 2, "mediaType": OCI, "artifactType": SOCI,
                       "config": {"mediaType": SOCI, "digest": sha(soci_config), "size": 2},
                       "layers": [{"mediaType": "application/octet-stream", "digest": sha(ztoc),
                                   "size": len(ztoc)}]}).encode()
    image["annotations"] = {comp.SOCI_INDEX_ANNOTATION: sha(soci)}
    image_bytes = json.dumps(image).encode()
    index = json.dumps({"schemaVersion": 2, "mediaType": OCI_INDEX, "manifests": [
        {"mediaType": OCI, "digest": sha(image_bytes), "size": len(image_bytes),
         "annotations": {comp.SOCI_INDEX_ANNOTATION: sha(soci)},
         "platform": {"architecture": architecture, "os": "linux"}},
        {"mediaType": OCI, "digest": sha(soci), "size": len(soci), "artifactType": SOCI,
         "annotations": {comp.SOCI_IMAGE_ANNOTATION: sha(image_bytes)},
         "platform": {"architecture": architecture, "os": "linux"}},
    ]}).encode()
    blobs = {sha(b): b for b in (config, layer, image_bytes, soci_config, ztoc, soci, index)}
    return index, blobs


def read_layer(path):
    with tarfile.open(path, "r:gz") as layer:
        return {m.name: (m, layer.extractfile(m).read() if m.isreg() else None) for m in layer}


# --- the spec and the architecture --------------------------------------------------


def test_the_architecture_picks_its_own_build_and_path():
    spec = spec_for()
    x64 = comp.resolve_components(spec, "amd64")
    arm = comp.resolve_components(spec, "arm64")

    assert x64.components[0].url.endswith("/x64.tar.gz") and x64.components[0].path == "opt/browser/v1"
    assert arm.components[0].url.endswith("/arm64.tar.gz") and arm.components[0].path == "opt/browser/v1-arm"
    assert x64.components[1] == arm.components[1]
    assert comp.completion_key("sha256:" + "a" * 64, x64) != comp.completion_key("sha256:" + "a" * 64, arm)


def test_an_architecture_with_no_build_is_refused_by_name():
    with pytest.raises(comp.ComponentError, match="no build for the image's architecture s390x"):
        comp.resolve_components(spec_for(), "s390x")


@pytest.mark.parametrize(
    "change, message",
    [
        ({"url": "http://registry.npmjs.org/x.tgz"}, "not https"),
        ({"url": "https://example.com/x.tgz"}, "not https on one of"),
        ({"sha256": "abc"}, "not 64 hex"),
        ({"path": "../etc"}, "not a plain relative path"),
        ({"path": "opt/browser/v1/inner"}, "overlaps"),
        ({"integrity": "sha1-x"}, "sha512"),
    ],
)
def test_a_malformed_component_is_refused(change, message):
    spec = spec_for()
    spec["components"][1].update(change)
    with pytest.raises(comp.ComponentError, match=message):
        comp.resolve_components(spec, "amd64")


def test_the_spec_is_read_from_json_text_and_empty_means_none():
    assert comp.parse_components("") is None
    assert comp.parse_components(json.dumps(spec_for()))["image"] == "virtual-participant"
    with pytest.raises(comp.ComponentError, match="schemaVersion"):
        comp.parse_components(json.dumps(dict(spec_for(), schemaVersion=2)))


# --- downloads and checksums ---------------------------------------------------------


def test_a_download_whose_sha256_differs_is_refused_and_not_retried(tmp_path):
    component = comp.resolve_components(spec_for(), "amd64").components[1]
    opener = Opener({component.url: NPM + b"tampered"})

    with pytest.raises(comp.ChecksumError, match="SHA-256"):
        comp.download_component(component, str(tmp_path), opener=opener, log=lambda _m: None)

    assert opener.requests == [component.url]
    assert list(tmp_path.iterdir()) == []


def test_a_download_that_differs_from_the_lockfile_integrity_is_refused(tmp_path):
    spec = spec_for()
    spec["components"][1]["integrity"] = integrity(b"something else")
    component = comp.resolve_components(spec, "amd64").components[1]

    with pytest.raises(comp.ChecksumError, match="integrity"):
        comp.download_component(component, str(tmp_path), opener=Opener({component.url: NPM}),
                                log=lambda _m: None)


def test_a_transient_failure_is_retried_and_a_404_is_not(tmp_path, monkeypatch):
    monkeypatch.setattr(comp.time, "sleep", lambda _s: None)
    component = comp.resolve_components(spec_for(), "amd64").components[1]

    class Flaky(Opener):
        def open(self, request, timeout=None):
            self.requests.append(request.full_url)
            if len(self.requests) == 1:
                raise urllib.error.URLError("reset")
            return Response(NPM)

    flaky = Flaky({})
    assert comp.download_component(component, str(tmp_path), opener=flaky, log=lambda _m: None)
    assert len(flaky.requests) == 2

    missing = Opener({component.url: urllib.error.HTTPError(component.url, 404, "nf", {}, None)})
    with pytest.raises(comp.ComponentError, match="cannot download"):
        comp.download_component(component, str(tmp_path), opener=missing, log=lambda _m: None)
    assert len(missing.requests) == 1


def test_a_redirect_to_plain_http_is_refused():
    handler = comp._HttpsRedirects()

    class Req:
        full_url = "https://github.com/x"

    with pytest.raises(comp.ComponentError, match="not https"):
        handler.redirect_request(Req(), None, 302, "Found", {}, "http://objects.example/x")


# --- the layer -----------------------------------------------------------------------


def _layer(tmp_path, spec=None, arch="amd64", npm=NPM, browser=BROWSER_X64):
    components = comp.resolve_components(spec or spec_for(browser, npm), arch)
    archives = {}
    for component, data in zip(components.components, (browser if arch == "amd64" else BROWSER_ARM, npm)):
        path = tmp_path / f"{component.sha256}.download"
        path.write_bytes(data)
        archives[component.name] = str(path)
    return components, comp.build_layer(components, archives, str(tmp_path / "layer.tar.gz"))


def test_the_layer_places_each_file_where_the_image_expects_it(tmp_path):
    _, layer = _layer(tmp_path)
    entries = read_layer(layer.path)

    assert entries["opt/browser/v1/chrome"][1] == b"x64 browser"
    assert entries["opt/browser/v1/locales/en-US.pak"][1] == b"strings"
    assert entries["srv/node_modules/@scope/sdk/dist/sdk.bundle.js"][1] == b"bundle"
    assert "srv/node_modules/@scope/sdk/package.json" in entries
    assert not any(name.startswith(("opt/browser/v1/package", "srv/node_modules/@scope/sdk/package/"))
                   for name in entries)
    # Each component's directory and every directory under it, and those above it.
    assert {n for n, (m, _) in entries.items() if m.isdir()} == {
        "opt", "opt/browser", "srv", "srv/node_modules", "srv/node_modules/@scope",
        "opt/browser/v1", "opt/browser/v1/locales", "srv/node_modules/@scope/sdk",
        "srv/node_modules/@scope/sdk/dist",
    }
    assert layer.files == 5


def test_the_directories_above_the_components_keep_the_owner_and_mode_the_image_has(tmp_path):
    """Left out, the extractor would create them root-owned, and the top layer's
    directory is the one the merged file system shows."""
    _, layer = _layer(tmp_path)
    entries = read_layer(layer.path)

    opt, srv = entries["opt"][0], entries["srv"][0]
    assert (opt.uid, opt.gid, opt.mode, opt.uname) == (0, 0, 0o755, "")
    assert (srv.uid, srv.gid, srv.mode, srv.uname) == (1000, 1000, 0o750, "appuser")
    names = list(entries)
    assert names.index("srv/node_modules/@scope") < names.index("srv/node_modules/@scope/sdk")


def test_a_directory_above_a_component_the_spec_does_not_describe_is_refused():
    spec = spec_for()
    spec["directories"] = [d for d in spec["directories"] if d["path"] != "srv/node_modules"]
    with pytest.raises(comp.ComponentError, match="owner and mode of srv/node_modules"):
        comp.resolve_components(spec, "amd64")


def test_the_layer_sets_owner_and_modes(tmp_path):
    _, layer = _layer(tmp_path)
    above = {d["path"] for d in spec_for()["directories"]}
    for name, (member, _) in read_layer(layer.path).items():
        if name in above:
            continue
        assert (member.uid, member.gid, member.uname, member.gname) == (1000, 1000, "appuser", "appuser")
        expected = 0o755 if member.isdir() or name.endswith("/chrome") else 0o644
        assert member.mode == expected, name


def test_the_layer_digests_are_of_its_bytes_and_repeatable(tmp_path):
    _, layer = _layer(tmp_path)
    data = open(layer.path, "rb").read()

    assert layer.digest == sha(data) and layer.size == len(data)
    assert layer.diff_id == sha(gzip.decompress(data))
    again = tmp_path / "again"
    again.mkdir()
    assert _layer(again)[1].digest == layer.digest


@pytest.mark.parametrize(
    "entry",
    [
        ("package/../../etc/passwd", b"x", 0o644),
        ("/etc/passwd", b"x", 0o644),
        ("other/file", b"x", 0o644),
    ],
)
def test_an_entry_outside_the_component_directory_is_refused(tmp_path, entry):
    npm = tgz([("package/package.json", b"{}", 0o644), entry])
    with pytest.raises(comp.ComponentError):
        _layer(tmp_path, npm=npm)


def test_a_link_in_an_archive_is_refused(tmp_path):
    buffer = io.BytesIO()
    with tarfile.open(fileobj=buffer, mode="w:gz") as out:
        link = tarfile.TarInfo("package/escape")
        link.type = tarfile.SYMTYPE
        link.linkname = "/etc"
        out.addfile(link)
    with pytest.raises(comp.ComponentError, match="not a regular file"):
        _layer(tmp_path, npm=buffer.getvalue())


def test_a_missing_executable_is_refused(tmp_path):
    browser = tgz([("resources.pak", b"r", 0o644)])
    with pytest.raises(comp.ComponentError, match="has no chrome"):
        _layer(tmp_path, browser=browser)


LICENSE_TEXT = b"Browser Binary License, Version 1\n"
LICENSE_URL = "https://github.com/o/r/raw/0123abc/BINARY-LICENSE.md"


def _with_licence(spec_doc, data=LICENSE_TEXT):
    spec_doc["components"][0]["files"] = [
        {"name": "BINARY-LICENSE.md", "url": LICENSE_URL,
         "sha256": hashlib.sha256(data).hexdigest(), "size": len(data)}
    ]
    return spec_doc


def test_a_listed_file_is_downloaded_checked_and_written_into_the_component_directory(tmp_path):
    spec_doc = _with_licence(spec_for())
    components = comp.resolve_components(spec_doc, "amd64")
    opener = opener_for(spec_doc, {LICENSE_URL: LICENSE_TEXT})
    archives = {
        c.name: comp.download_component(c, str(tmp_path), opener=opener, log=lambda _m: None)
        for c in components.components
    }
    layer = comp.build_layer(components, archives, str(tmp_path / "layer.tar.gz"))
    entries = read_layer(layer.path)

    member, data = entries["opt/browser/v1/BINARY-LICENSE.md"]
    assert data == LICENSE_TEXT
    assert (member.uid, member.gid, member.mode) == (1000, 1000, 0o644)
    assert LICENSE_URL in opener.requests
    assert layer.files == 6


def test_a_listed_file_whose_sha256_differs_is_refused(tmp_path):
    spec_doc = _with_licence(spec_for())
    components = comp.resolve_components(spec_doc, "amd64")
    opener = opener_for(spec_doc, {LICENSE_URL: b"other text, same length!!!!!!!!!!"})

    with pytest.raises(comp.ChecksumError, match="BINARY-LICENSE.md"):
        comp.download_component(components.components[0], str(tmp_path), opener=opener, log=lambda _m: None)


@pytest.mark.parametrize("name", ["", "sub/LICENSE", "..", "LICENSE\n"])
def test_a_listed_file_needs_a_plain_file_name(name):
    spec_doc = _with_licence(spec_for())
    spec_doc["components"][0]["files"][0]["name"] = name

    with pytest.raises(comp.ComponentError):
        comp.resolve_components(spec_doc, "amd64")


def test_a_listed_file_is_part_of_the_completion_key():
    plain = comp.resolve_components(spec_for(), "amd64")
    licensed = comp.resolve_components(_with_licence(spec_for()), "amd64")

    assert comp.completion_key(sha(b"img"), plain) != comp.completion_key(sha(b"img"), licensed)


# --- the manifest ------------------------------------------------------------------


def test_the_layer_is_appended_to_the_config_manifest_and_index(tmp_path):
    index, blobs = soci_image("vp")
    _, layer = _layer(tmp_path)
    plan = comp.plan_image(blobs.__getitem__, sha(index))

    done = comp.append_layer(plan, layer, "add components")

    new_index = json.loads(done.blobs[done.digest])
    image_d, soci_d = new_index["manifests"]
    manifest = json.loads(done.blobs[image_d["digest"]])
    config = json.loads(done.blobs[manifest["config"]["digest"]])
    old_manifest = json.loads(blobs[plan.manifest_digest])
    assert done.media_type == OCI_INDEX and done.digest == sha(done.blobs[done.digest])
    assert manifest["layers"][:-1] == old_manifest["layers"]
    assert manifest["layers"][-1] == {"mediaType": "application/vnd.oci.image.layer.v1.tar+gzip",
                                      "digest": layer.digest, "size": layer.size}
    assert manifest["annotations"] == old_manifest["annotations"]
    assert config["rootfs"]["diff_ids"] == [sha(b"d1"), layer.diff_id]
    assert config["history"][-1]["created_by"] == "add components"
    assert config["history"][-1]["created"] == "2026-12-01T00:00:00Z"
    # The SOCI index is the same blob, now bound to the new image manifest.
    assert soci_d["digest"] == json.loads(index)["manifests"][1]["digest"]
    assert soci_d["annotations"][comp.SOCI_IMAGE_ANNOTATION] == image_d["digest"]
    assert image_d["size"] == len(done.blobs[image_d["digest"]])


def test_a_plain_manifest_gets_the_layer_without_an_index(tmp_path):
    config = json.dumps({"architecture": "arm64", "rootfs": {"diff_ids": []}}).encode()
    manifest = manifest_for(config, [b"base"])
    _, layer = _layer(tmp_path, arch="arm64")
    plan = comp.plan_image({sha(config): config, sha(manifest): manifest}.__getitem__, sha(manifest))

    done = comp.append_layer(plan, layer, "add")

    assert plan.architecture == "arm64"
    assert done.media_type == OCI and set(done.blobs) == {done.digest, json.loads(done.blobs[done.digest])["config"]["digest"]}


# --- the custom resource ------------------------------------------------------------


class FakeCfn:
    def __init__(self, status="CREATE_IN_PROGRESS"):
        self.status = status

    def describe_stacks(self, StackName):
        return {"Stacks": [{"StackStatus": self.status, "LastUpdatedTime": "t1"}]}


class FakeLambda:
    def __init__(self):
        self.invocations = []

    def invoke(self, **kw):
        self.invocations.append(kw)
        return {}


class Context:
    invoked_function_arn = f"arn:aws:lambda:{REGION}:{ACCOUNT}:function:boot"
    log_stream_name = "stream"

    def __init__(self, seconds=900.0):
        self.seconds = seconds

    def get_remaining_time_in_millis(self):
        return int(self.seconds * 1000)


@pytest.fixture
def aws(monkeypatch, tmp_path):
    clients = {"ecr": FakeEcr(), "s3": FakeS3(), "cloudformation": FakeCfn(), "lambda": FakeLambda()}
    monkeypatch.setattr(bootstrap, "client", lambda service, region: clients[service])
    monkeypatch.setattr(bootstrap, "send", lambda event, result, context=None: None)
    monkeypatch.setattr(bootstrap, "COMPONENTS_WORK_DIR", str(tmp_path / "work"))
    opener = opener_for(spec_for())
    monkeypatch.setattr(comp, "default_opener", lambda: opener)
    clients["opener"] = opener
    return clients


def _props(s3, image, prefix, spec=None):
    key, hexdigest, _ = publish_to_s3(s3, BUCKET, prefix, {"virtual-participant": image})
    return {"ServiceToken": "arn", "Mode": "copy", "RepositoryUri": REPO_URI, "SourceBucket": BUCKET,
            "ManifestKey": key, "ManifestSha256": hexdigest,
            "Components": json.dumps(spec or spec_for())}


def _event(request, props, old=None):
    event = {"RequestType": request, "StackId": STACK_ID, "RequestId": "r1",
             "LogicalResourceId": "ImageBootstrap", "ResponseURL": "https://example.com/r",
             "ResourceProperties": props}
    if old is not None:
        event["OldResourceProperties"] = old
        event["PhysicalResourceId"] = "p"
    return event


def test_create_copies_the_image_completes_it_and_answers_its_digest(aws):
    index, _ = image = soci_image("v1")
    props = _props(aws["s3"], image, "lma/0.5.0/images")

    out = bootstrap.handler(_event("Create", props), Context())

    assert out["Status"] == "SUCCESS", out
    digest = out["Data"]["ImageDigest"]
    assert digest != sha(index) and digest in aws["ecr"].images
    manifest, tags = aws["ecr"].images[digest]
    assert any(t.startswith(comp.COMPONENT_TAG_PREFIX) for t in tags)
    assert oci_ecr.content_tag(digest) in tags
    # Every manifest the completed index names is in the repository, and so is the layer.
    for child in json.loads(manifest)["manifests"]:
        assert child["digest"] in aws["ecr"].images
    assert len(aws["opener"].requests) == 2


def test_a_repeated_run_downloads_nothing_and_answers_the_same_digest(aws):
    props = _props(aws["s3"], soci_image("v1"), "lma/0.5.0/images")
    first = bootstrap.handler(_event("Create", props), Context())
    requests = len(aws["opener"].requests)

    second = bootstrap.handler(_event("Create", props), Context())

    assert second["Data"]["ImageDigest"] == first["Data"]["ImageDigest"]
    assert second["PhysicalResourceId"] == first["PhysicalResourceId"]
    assert len(aws["opener"].requests) == requests


def test_an_update_keeps_the_previous_completed_image_and_deletes_older_ones(aws):
    aws["cloudformation"].status = "UPDATE_IN_PROGRESS"
    props = [_props(aws["s3"], soci_image(f"v{n}"), f"lma/0.5.{n}/images") for n in (1, 2, 3)]
    first = bootstrap.handler(_event("Create", props[0]), Context())["Data"]["ImageDigest"]
    second = bootstrap.handler(_event("Update", props[1], old=props[0]), Context())["Data"]["ImageDigest"]
    assert first in aws["ecr"].images and second in aws["ecr"].images

    third = bootstrap.handler(_event("Update", props[2], old=props[1]), Context())["Data"]["ImageDigest"]

    assert first not in aws["ecr"].images
    assert {second, third} <= set(aws["ecr"].images)


def test_a_checksum_failure_fails_the_resource_and_adds_nothing(aws, monkeypatch):
    bad = opener_for(spec_for(), {"https://registry.npmjs.org/@scope/sdk/-/sdk-1.0.0.tgz": NPM + b"!"})
    monkeypatch.setattr(comp, "default_opener", lambda: bad)
    index, blobs = image = soci_image("v1")
    props = _props(aws["s3"], image, "lma/0.5.0/images")

    out = bootstrap.handler(_event("Create", props), Context())

    assert out["Status"] == "FAILED" and "ChecksumError" in out["Reason"]
    assert not any(t.startswith(comp.COMPONENT_TAG_PREFIX)
                   for _, tags in aws["ecr"].images.values() for t in tags)


def test_too_little_time_left_continues_in_another_invocation(aws):
    props = _props(aws["s3"], soci_image("v1"), "lma/0.5.0/images")

    out = bootstrap.handler(_event("Create", props), Context(seconds=comp.COMPONENT_SECONDS - 60))

    assert out == {"Status": "CONTINUED"}
    assert len(aws["lambda"].invocations) == 1 and aws["opener"].requests == []


def test_a_rollback_that_fails_still_answers_the_completed_digest(aws, monkeypatch):
    props = _props(aws["s3"], soci_image("v1"), "lma/0.5.0/images")
    done = bootstrap.handler(_event("Create", props), Context())["Data"]["ImageDigest"]
    aws["cloudformation"].status = "UPDATE_ROLLBACK_IN_PROGRESS"
    monkeypatch.setattr(bootstrap, "copy", lambda *a, **k: (_ for _ in ()).throw(bootstrap.BootstrapError("x")))

    out = bootstrap.handler(_event("Update", props, old=props), Context())

    assert out["Status"] == "SUCCESS" and out["Data"]["ImageDigest"] == done


def test_without_components_the_answer_is_unchanged(aws):
    props = _props(aws["s3"], soci_image("v1"), "lma/0.5.0/images")
    props.pop("Components")

    out = bootstrap.handler(_event("Create", props), Context())

    assert out["Data"] == {"RepositoryUri": REPO_URI, "ImageCount": "1"}
    assert aws["opener"].requests == []


def test_the_garbage_collection_counts_a_component_tag_as_its_own(tmp_path):
    fake = FakeEcr()
    index, blobs = soci_image("old")
    fake.seed_image(index, blobs, [oci_ecr.content_tag(sha(index)), comp.COMPONENT_TAG_PREFIX + "a" * 64])
    for digest, data in blobs.items():
        if json.loads(data if data.startswith(b"{") else b"{}").get("config"):
            fake.seed_image(data, blobs, [oci_ecr.content_tag(digest)])
    copier = oci_ecr.Copier(oci_ecr.parse_repository_uri(REPO_URI), comp.OverlaySource(
        oci_ecr.LayoutSource(), {}, {}), ecr_client=fake)
    keep_index, keep_blobs = soci_image("new")
    fake.seed_image(keep_index, keep_blobs, [oci_ecr.content_tag(sha(keep_index))])

    plain = oci_ecr.garbage_collect(copier, {sha(keep_index)}, dry_run=True)
    managed = oci_ecr.garbage_collect(copier, {sha(keep_index)}, dry_run=True,
                                      managed_tag_prefixes=(comp.COMPONENT_TAG_PREFIX,))

    assert sha(index) in plain.kept_foreign and sha(index) in managed.deleted


def test_too_little_time_left_in_the_chain_fails_by_name(aws):
    props = _props(aws["s3"], soci_image("v1"), "lma/0.5.0/images")
    event = _event("Create", props)
    limit = bootstrap.chain_limit(props)
    event[bootstrap.CONTINUATION_KEY] = {"invocation": 2, "startedAt": bootstrap.now() - (limit - 300)}

    out = bootstrap.handler(event, Context())

    assert out["Status"] == "FAILED" and "could not be added before the resource's ServiceTimeout" in out["Reason"]
    assert aws["lambda"].invocations == [] and aws["opener"].requests == []
