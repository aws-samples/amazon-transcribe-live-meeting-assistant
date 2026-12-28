# Copyright (c) 2025 Amazon.com
# This file is licensed under the MIT-0 License.
"""The GovCloud step of ``lma publish --govcloud``.

The ordinary publish runs first and uploads the commercial templates and every
artifact. This step then reads the uploaded tree back, starting at
``<prefix>/lma-main.yaml`` and following each nested stack's ``TemplateURL``,
transforms it (:func:`.transform.transform_tree`), lints the result for
us-gov-west-1 (:func:`lint_templates`), and uploads it beside the commercial
copies:

* ``<prefix>/lma-main-govcloud.yaml`` for the main template, and
* ``<prefix>/<version>/govcloud/<key under the version>`` for each nested one,

with every ``TemplateURL`` pointing at the GovCloud copy. The commercial
templates are not touched, so a commercial and a GovCloud build can share a
bucket layout without colliding. Nothing is uploaded if the transform or the
lint fails.
"""

from __future__ import annotations

import logging
import os
import re
import shutil
import subprocess
import tempfile
from dataclasses import dataclass, field
from typing import Any, Callable, Dict, List, Optional, Tuple

from lma_sdk._core.govcloud import cfn_yaml, rules
from lma_sdk._core.govcloud.engine import TransformError
from lma_sdk._core.govcloud.transform import TreeResult, transform_tree

logger = logging.getLogger(__name__)

#: The Region the transformed templates are linted for, whatever Region the
#: build runs in: cfn-lint's per-Region resource registry is what reports a
#: resource type the Region does not offer (E3006).
LINT_REGION = rules.SUPPORTED_REGION

MAIN_TEMPLATE = "lma-main.yaml"
GOVCLOUD_MAIN_TEMPLATE = "lma-main-govcloud.yaml"
GOVCLOUD_DIR = "govcloud"

_PATH_STYLE = re.compile(
    r"^https://s3[.-](?P<region>[a-z0-9-]+)\.amazonaws\.com/(?P<bucket>[^/]+)/(?P<key>.+)$"
)
_VIRTUAL_STYLE = re.compile(
    r"^https://(?P<bucket>[^/]+)\.s3[.-](?P<region>[a-z0-9-]+)\.amazonaws\.com/(?P<key>.+)$"
)


class GovCloudPublishError(RuntimeError):
    """The GovCloud templates could not be produced."""


@dataclass
class LintResult:
    errors: List[str] = field(default_factory=list)
    warnings: int = 0


@dataclass
class GovCloudPublishResult:
    template_url: str
    template_key: str
    tree: TreeResult
    lint: LintResult
    uploaded: Dict[str, str]

    def summary_lines(self) -> List[str]:
        lines = self.tree.summary_lines()
        lines.append(
            f"cfn-lint --region {LINT_REGION}: {len(self.lint.errors)} error(s), "
            f"{self.lint.warnings} warning(s) over {len(self.uploaded)} template(s)"
        )
        return lines


def parse_template_url(url: Any) -> Tuple[str, str]:
    """``(bucket, key)`` of an S3 template URL, either addressing style."""
    if not isinstance(url, str):
        raise GovCloudPublishError(f"TemplateURL {url!r} is not a plain URL")
    for pattern in (_PATH_STYLE, _VIRTUAL_STYLE):
        match = pattern.match(url)
        if match:
            return match.group("bucket"), match.group("key")
    raise GovCloudPublishError(f"TemplateURL {url!r} is not an S3 URL")


def govcloud_key(key: str, prefix: str, prefix_and_version: str) -> str:
    """Where the GovCloud copy of the template at ``key`` is uploaded."""
    if key == f"{prefix}/{MAIN_TEMPLATE}":
        return f"{prefix}/{GOVCLOUD_MAIN_TEMPLATE}"
    head = f"{prefix_and_version}/"
    if not key.startswith(head):
        raise GovCloudPublishError(
            f"the nested template {key} is outside this publish's {head} prefix"
        )
    return f"{head}{GOVCLOUD_DIR}/{key[len(head) :]}"


def lint_templates(
    paths: List[str],
    region: str = LINT_REGION,
    run: Callable[..., subprocess.CompletedProcess] = subprocess.run,
) -> LintResult:
    """cfn-lint the templates for ``region``; the result's ``errors`` are its E lines.

    cfn-lint is offline: it needs neither credentials nor a network. It is
    required: a GovCloud publish without it fails, since without the gate a
    resource type the Region lacks would only be found by a failed deployment.
    The file paths come before ``--region``, which otherwise takes them as more
    Regions.
    """
    if not paths:
        return LintResult()
    if shutil.which("cfn-lint") is None:
        raise GovCloudPublishError(
            "cfn-lint is not installed, and a GovCloud publish lints its templates for "
            f"{region} with it. Install it (pip install cfn-lint) and publish again."
        )
    result = run(
        ["cfn-lint", *paths, "--region", region, "--format", "parseable"],
        capture_output=True,
        text=True,
        check=False,
    )
    errors: List[str] = []
    warnings = 0
    for line in (result.stdout or "").splitlines() + (result.stderr or "").splitlines():
        fields = line.split(":")
        code = next((f for f in fields if re.fullmatch(r"[EWI]\d{4}", f)), None)
        if code is None:
            if line.strip() and result.returncode not in (0, 4, 8, 12):
                errors.append(line.strip())  # cfn-lint itself failed
            continue
        if code.startswith("E"):
            errors.append(line.strip())
        elif code.startswith("W"):
            warnings += 1
    # Exit codes are a bit mask: 2 errors, 4 warnings, 8 informational. Any other
    # failure (1, or a crash) with no E line still fails the gate.
    if result.returncode not in (0, 2, 4, 6, 8, 10, 12, 14) and not errors:
        errors.append(
            f"cfn-lint exited with {result.returncode}: {(result.stderr or '').strip()[:500]}"
        )
    return LintResult(errors, warnings)


def publish_govcloud(
    *,
    s3: Any,
    bucket: str,
    region: str,
    prefix: str,
    prefix_and_version: str,
    options: Optional[rules.TransformOptions] = None,
    validate: Optional[Callable[[str], None]] = None,
    lint: Callable[[List[str]], LintResult] = lint_templates,
    workdir: Optional[str] = None,
) -> GovCloudPublishResult:
    """Transform the published tree for GovCloud, lint it, and upload it."""
    cache: Dict[str, Dict[str, Any]] = {}

    def read(key: str) -> Dict[str, Any]:
        if key not in cache:
            body = s3.get_object(Bucket=bucket, Key=key)["Body"].read().decode("utf-8")
            cache[key] = cfn_yaml.loads(body)
        return cache[key]

    def loader(kind: str, parent: Optional[str], resource: Optional[Dict[str, Any]]):
        if resource is None:
            if kind != "main":
                raise GovCloudPublishError(
                    f"no published copy of the standalone template {kind}"
                )
            key = f"{prefix}/{MAIN_TEMPLATE}"
        else:
            url = (resource.get("Properties") or {}).get("TemplateURL")
            url_bucket, key = parse_template_url(url)
            if url_bucket != bucket:
                raise GovCloudPublishError(
                    f"{parent}: a nested template is in bucket {url_bucket}, not {bucket}"
                )
        return key, read(key)

    try:
        tree = transform_tree(loader, options)
    except TransformError as error:
        raise GovCloudPublishError(str(error)) from error

    # Point each nested stack at its parent's GovCloud copy of the child.
    keys = {
        location: govcloud_key(location, prefix, prefix_and_version)
        for location in tree.nodes
    }
    for (parent, logical_id), child in tree.edges.items():
        resource = tree.nodes[parent].template["Resources"][logical_id]
        resource["Properties"]["TemplateURL"] = (
            f"https://s3.{region}.amazonaws.com/{bucket}/{keys[child]}"
        )

    own_dir = workdir is None
    workdir = workdir or tempfile.mkdtemp(prefix="lma-govcloud-")
    try:
        paths: Dict[str, str] = {}
        for location, node in tree.nodes.items():
            path = os.path.join(workdir, keys[location])
            os.makedirs(os.path.dirname(path), exist_ok=True)
            cfn_yaml.dump(node.template, path)
            paths[location] = path
        lint_result = lint(list(paths.values()))
        if lint_result.errors:
            raise GovCloudPublishError(
                f"cfn-lint --region {LINT_REGION} found {len(lint_result.errors)} error(s) in the "
                "GovCloud templates:\n"
                + "\n".join(f"  {e}" for e in lint_result.errors[:50])
            )
        uploaded: Dict[str, str] = {}
        # Children first, so a parent never names a template that is not there yet.
        for location in reversed(list(tree.nodes)):
            s3.upload_file(paths[location], bucket, keys[location])
            uploaded[location] = keys[location]
        main_key = keys[tree.root]
        url = f"https://s3.{region}.amazonaws.com/{bucket}/{main_key}"
        if validate is not None:
            validate(url)
        return GovCloudPublishResult(url, main_key, tree, lint_result, uploaded)
    finally:
        if own_dir:
            shutil.rmtree(workdir, ignore_errors=True)
