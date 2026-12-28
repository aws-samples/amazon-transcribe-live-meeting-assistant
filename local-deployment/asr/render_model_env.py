#!/usr/bin/env python3
# Copyright (c) 2025 Amazon.com
# This file is licensed under the MIT-0 License.
# See the LICENSE file in the project root for full license information.
"""Print the model.env of an ASR bundle (lma-asr-microvm-stack/source/catalog.json),
rendered by the same code the stack's AsrImageSource custom resource uses, so the
local deployment's ASR image downloads and configures exactly what a stack's would.

    python3 render_model_env.py <bundle id> <catalog.json> <asr_image_source dir>
"""

import json
import sys
import types


def main(argv: list) -> int:
    bundle_id, catalog_path, image_source_dir = argv[1:4]
    # The custom resource imports boto3 at module level; rendering needs none of it.
    sys.modules.setdefault("boto3", types.SimpleNamespace(client=lambda *_a, **_k: None))
    sys.path.insert(0, image_source_dir)
    import index as image_source  # noqa: PLC0415  # pylint: disable=import-error

    with open(catalog_path, encoding="utf-8") as handle:
        catalog = json.load(handle)
    bundle = next((b for b in catalog["bundles"] if b["id"] == bundle_id), None)
    if bundle is None:
        ids = ", ".join(b["id"] for b in catalog["bundles"])
        sys.exit(f"unknown ASR bundle {bundle_id!r}; one of: {ids}")
    selection = image_source.resolve(
        {"BundleId": bundle_id, "BaselineMemoryMiB": str(bundle.get("baselineMemoryMiB", 8192))},
        catalog,
    )
    sys.stdout.write(image_source.render_model_env(selection))
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv))
