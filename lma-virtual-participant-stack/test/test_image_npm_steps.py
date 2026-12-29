# Copyright (c) 2025 Amazon.com
# This file is licensed under the MIT-0 License.
# See the LICENSE file in the project root for full license information.
"""What the npm steps of the Virtual Participant and transcriber images leave in them.

npm keeps a copy of every package tarball it downloads in its cache (~/.npm by
default). A layer that holds the cache holds those tarballs, including the ones
the Virtual Participant image is published without (deploy-time-components.json),
so each RUN step that runs npm, npx or yarn in a published stage uses a cache in
/tmp that the same step deletes. The publish's image check
(lib/lma_sdk/lma_sdk/_core/image_scan.py) reads the built image for the same thing.
"""

from __future__ import annotations

import re
from pathlib import Path

REPO = Path(__file__).resolve().parents[2]
VP = REPO / "lma-virtual-participant-stack" / "backend" / "Dockerfile"
TRANSCRIBER = REPO / "lma-websocket-transcriber-stack" / "source" / "app" / "Dockerfile"
NPM = re.compile(r"(?<![\w/.-])(npm|npx|yarn)\s")


def _stages(path: Path) -> list[tuple[str, list[str]]]:
    """``[(stage name, [instruction, ...])]``, comments dropped and continuations joined."""
    stages: list[tuple[str, list[str]]] = []
    text = "\n".join(line for line in path.read_text().splitlines() if not line.lstrip().startswith("#"))
    for instruction in re.sub(r"\\\n", " ", text).splitlines():
        instruction = instruction.strip()
        if instruction.upper().startswith("FROM "):
            name = instruction.split()[-1] if " AS " in instruction.upper() else f"stage{len(stages)}"
            stages.append((name, []))
        elif instruction and stages:
            stages[-1][1].append(instruction)
    return stages


def test_each_vp_npm_step_uses_a_cache_it_deletes():
    (_, steps), = _stages(VP)
    npm_steps = [s for s in steps if s.startswith("RUN ") and NPM.search(s)]

    assert npm_steps, "expected the npm install step"
    for step in npm_steps:
        assert "npm_config_cache=/tmp/npm-cache" in step, step
        assert "rm -rf /tmp/npm-cache /tmp/node-compile-cache /root/.npm" in step, step
        # The deletion comes after the last npm or npx command of the step.
        last = max(m.start() for m in NPM.finditer(step))
        assert step.index("rm -rf /tmp/npm-cache") > last, step


def test_the_vp_image_keeps_only_its_production_dependencies():
    (_, steps), = _stages(VP)
    step = next(s for s in steps if "npm ci" in s)

    assert "ARG LMA_VP_DEV_DEPENDENCIES=omit" in steps
    assert 'if [ "${LMA_VP_DEV_DEPENDENCIES}" = omit ]; then npm prune --omit=dev; fi' in step
    assert step.index("npm run build") < step.index("npm prune") and "npx --no-install esbuild" in step


def test_no_later_vp_step_copies_the_installed_files_into_another_layer():
    """A recursive chown of /srv or /opt/cloakbrowser after they are written would."""
    (_, steps), = _stages(VP)
    npm = next(i for i, s in enumerate(steps) if "npm ci" in s)
    browser = next(i for i, s in enumerate(steps) if "cloakbrowser install" in s)

    assert steps[npm].rstrip().endswith("chown -R appuser:appuser /srv")
    assert steps[browser].rstrip().endswith('chown -R appuser:appuser "${CLOAKBROWSER_CACHE_DIR}"')
    assert steps.index("RUN useradd -m -d /home/appuser -s /bin/bash appuser") < browser
    for step in steps[npm + 1 :]:
        for target in re.findall(r"chown\s+(?:-R\s+)?\S+\s+([^;&|]+)", step):
            assert "/srv " not in f"{target} " and "/opt/cloakbrowser" not in target, step


def test_the_transcriber_runs_npm_only_in_its_builder_stage():
    """Its runtime stage copies node, the pruned node_modules and dist from the builder, not npm's cache."""
    stages = dict(_stages(TRANSCRIBER))
    runtime = stages["runtime"]

    assert any("npm ci" in s for s in stages["builder"]) and "RUN npm prune --production" in stages["builder"]
    assert not [s for s in runtime if s.startswith("RUN ") and NPM.search(s)]
    copied = [s for s in runtime if s.startswith("COPY --from=builder")]
    assert copied == ["COPY --from=builder /usr/local/bin/node /usr/local/bin/node",
                      'COPY --from=builder "/app/node_modules/" "/app/node_modules"',
                      'COPY --from=builder "/app/dist" "/app/dist"']
