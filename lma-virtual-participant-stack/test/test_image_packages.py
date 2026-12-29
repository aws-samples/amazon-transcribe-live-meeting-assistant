# Copyright (c) 2025 Amazon.com
# This file is licensed under the MIT-0 License.
# See the LICENSE file in the project root for full license information.
"""The operating-system packages of the Virtual Participant and transcriber images.

These tests read the build files. The images themselves are checked by the
builds: install-os-packages.sh and the transcriber's Dockerfile stop when
``dpkg --audit`` or ``apt-get check`` reports anything.
"""

from __future__ import annotations

import hashlib
import json
import re
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
VP = ROOT / "lma-virtual-participant-stack"
VP_BACKEND = VP / "backend"
INSTALL = (VP_BACKEND / "scripts" / "install-os-packages.sh").read_text()
ENTRYPOINT = (VP_BACKEND / "entrypoint.sh").read_text()
VP_DOCKERFILE = (VP_BACKEND / "Dockerfile").read_text()
TRANSCRIBER_DOCKERFILE = (ROOT / "lma-websocket-transcriber-stack" / "source" / "app" / "Dockerfile").read_text()
SPEC = json.loads((VP / "deploy-time-components.json").read_text())
DEPLOY_TIME_NOTICE = (VP_BACKEND / "notices" / "DEPLOY-TIME-COMPONENTS.txt").read_text()

CLOAKBROWSER_LICENCE = "CloakBrowser Binary License, Version 1.3"
CLOAKBROWSER_LICENCE_URL = "https://github.com/CloakHQ/CloakBrowser/blob/main/BINARY-LICENSE.md"


def _apt_install_list(script: str) -> set[str]:
    """The package names of the first ``apt-get install`` in ``script``."""
    match = re.search(r"apt-get install -y --no-install-recommends \\\n(.*?)\n\n", script, re.S)
    assert match, "the package list was not found"
    return set(match.group(1).replace("\\", " ").split())


def _shell_code(text: str) -> str:
    """``text`` without its comment lines."""
    return "\n".join(line for line in text.splitlines() if not line.lstrip().startswith("#"))


# --- no window manager ------------------------------------------------------------


def test_the_vp_image_installs_no_window_manager() -> None:
    packages = _apt_install_list(INSTALL)

    assert {"xvfb", "x11vnc", "xdotool", "pulseaudio"} <= packages
    assert packages.isdisjoint({"fluxbox", "openbox", "xfwm4", "icewm", "matchbox-window-manager"})


def test_the_entrypoint_starts_no_window_manager() -> None:
    code = _shell_code(ENTRYPOINT)

    assert "fluxbox" not in code.lower()
    assert re.search(r"^Xvfb :99 ", code, re.M)


def test_the_browser_window_is_placed_without_a_window_manager() -> None:
    index = (VP_BACKEND / "src" / "index.ts").read_text()

    assert "`--window-size=${WINDOW_WIDTH},${WINDOW_HEIGHT}`" in index
    assert "'--window-position=0,0'" in index
    assert "const WINDOW_WIDTH = 1920;" in index


def test_the_webex_dialog_dismissal_uses_only_core_x11_calls() -> None:
    webex = (VP_BACKEND / "src" / "webex.ts").read_text()

    assert "'getwindowfocus'" in webex and "'windowfocus'" in webex
    # These two need a window manager's _NET_ACTIVE_WINDOW support.
    assert "'getactivewindow'" not in webex and "'windowactivate'" not in webex


# --- a consistent dpkg database ---------------------------------------------------


def test_pulseaudio_is_installed_with_a_stand_in_for_the_alsa_plugins() -> None:
    standin = INSTALL.index("dpkg -i \"$standin/lma-vp-no-alsa-plugins.deb\"")
    control = INSTALL[INSTALL.index("Package: lma-vp-no-alsa-plugins") : INSTALL.index("CONTROL\ncat")]

    assert standin < INSTALL.index("apt-get install -y --no-install-recommends")
    assert "Provides: libasound2-plugins\n" in control
    assert "Conflicts: libasound2-plugins\n" in control
    assert "Architecture: all\n" in control
    assert "libasound2-plugins" not in _apt_install_list(INSTALL)


def test_the_stand_in_is_listed_as_part_of_lma_not_as_a_debian_source() -> None:
    assert '$1 == "lma-vp-no-alsa-plugins"' in VP_DOCKERFILE
    assert VP_DOCKERFILE.index('$1 == "lma-vp-no-alsa-plugins"') < VP_DOCKERFILE.index(
        "https://snapshot.debian.org/package/%s/%s/"
    )


def test_the_vp_package_install_checks_dpkg_and_apt_after_the_purge() -> None:
    code = _shell_code(INSTALL)

    assert code.index('deploy_time_debs.py" purge') < code.index('test -z "$(dpkg --audit)"')
    assert code.index('test -z "$(dpkg --audit)"') < code.index("apt-get check")
    assert "--force" not in code


def test_the_vp_image_keeps_apt() -> None:
    code = _shell_code(INSTALL) + _shell_code(VP_DOCKERFILE)

    assert "dpkg --purge" not in code and "apt-get remove" not in code
    assert "rm -rf /var/lib/dpkg" not in code


# --- the transcriber keeps its package manager -------------------------------------


def _runtime_stage(dockerfile: str) -> str:
    return dockerfile[dockerfile.index("AS runtime") :]


def test_the_transcriber_removes_nothing_around_the_package_manager() -> None:
    runtime = _shell_code(_runtime_stage(TRANSCRIBER_DOCKERFILE))

    assert "--force-depends" not in runtime and "--force-remove-essential" not in runtime
    assert "dpkg --purge" not in runtime
    for path in ("/var/lib/dpkg", "/usr/bin/apt", "/usr/bin/gpgv", "/var/lib/apt "):
        assert path not in runtime, path
    assert "/var/lib/apt/lists/*" in runtime


def test_the_transcriber_build_checks_dpkg_and_apt() -> None:
    runtime = _shell_code(_runtime_stage(TRANSCRIBER_DOCKERFILE))

    assert "apt-get -y upgrade" in runtime
    assert runtime.index("apt-get -y upgrade") < runtime.index('test -z "$(dpkg --audit)"')
    assert runtime.index('test -z "$(dpkg --audit)"') < runtime.index("apt-get check")


# --- the CloakBrowser licence -------------------------------------------------------


def _cloakbrowser() -> dict:
    return next(c for c in SPEC["components"] if c["name"] == "CloakBrowser Chromium")


def test_the_deploy_time_notice_names_the_cloakbrowser_licence() -> None:
    text = " ".join(DEPLOY_TIME_NOTICE.split())

    assert CLOAKBROWSER_LICENCE in text
    assert CLOAKBROWSER_LICENCE_URL in text
    assert "/opt/cloakbrowser/chromium-<version>/BINARY-LICENSE.md" in text
    # The notice no longer says that every component's terms are in its directory.
    assert "which are in the component's directory" not in text


def test_imagebootstrap_writes_the_cloakbrowser_licence_pinned_to_a_commit() -> None:
    (licence,) = _cloakbrowser()["files"]

    assert licence["name"] == "BINARY-LICENSE.md"
    assert licence["license"] == CLOAKBROWSER_LICENCE
    assert re.fullmatch(
        r"https://github\.com/CloakHQ/CloakBrowser/raw/[0-9a-f]{40}/BINARY-LICENSE\.md", licence["url"]
    )
    assert re.fullmatch(r"[0-9a-f]{64}", licence["sha256"]) and licence["size"] > 0


def test_the_cloakbrowser_licence_pin_is_well_formed_for_the_bootstrap() -> None:
    from lma_sdk._core.image_bootstrap import components as comp

    for arch in ("amd64", "arm64"):
        resolved = comp.resolve_components(SPEC, arch)
        browser = next(c for c in resolved.components if c.name == "CloakBrowser Chromium")
        assert [f.name for f in browser.files] == ["BINARY-LICENSE.md"]
        assert hashlib.sha256(b"").hexdigest() != browser.files[0].sha256


# --- the transcriber's ffmpeg is built with shared libraries --------------------------


def _ffmpeg_stage(dockerfile: str) -> str:
    return dockerfile[dockerfile.index("AS ffmpeg-build") : dockerfile.index("AS runtime")]


def test_the_transcriber_ffmpeg_uses_its_own_shared_libraries() -> None:
    stage = _ffmpeg_stage(TRANSCRIBER_DOCKERFILE)

    assert "--enable-shared --disable-static" in stage
    assert "--disable-everything" in stage
    assert "--extra-ldflags=-Wl,-rpath,/usr/local/lib/lma-ffmpeg" in stage
    # The link check is an if, so that it can stop the build (a pipeline that starts
    # with ! never does under set -e).
    assert "if ldd /usr/local/bin/ffmpeg /usr/local/lib/lma-ffmpeg/lib*.so.*" in stage
    assert "! ldd" not in stage
    assert "--enable-gpl" not in stage and "--enable-nonfree" not in stage
    runtime = _runtime_stage(TRANSCRIBER_DOCKERFILE)
    assert "COPY --from=ffmpeg-build /usr/local/lib/lma-ffmpeg/ /usr/local/lib/lma-ffmpeg/" in runtime
    assert "COPY --from=ffmpeg-build /usr/local/bin/ffmpeg /usr/local/bin/ffmpeg" in runtime


def test_the_transcriber_ffmpeg_source_lists_all_four_files_of_the_source_package() -> None:
    stage = _ffmpeg_stage(TRANSCRIBER_DOCKERFILE)

    assert 'signature="${orig}.asc"' in stage
    assert 'for f in "${orig}" "${signature}" "${patches}" "${dsc}"; do test -s' in stage
    for name in ("${orig}", "${signature}", "${patches}", "${dsc}"):
        assert f'SHA-256 $(sum "{name}")' in stage, name


# --- no package manager in the runtime images ---------------------------------------


def test_the_transcriber_runtime_is_not_the_node_image() -> None:
    runtime = _runtime_stage(TRANSCRIBER_DOCKERFILE)
    line = TRANSCRIBER_DOCKERFILE[: TRANSCRIBER_DOCKERFILE.index("AS runtime")].rsplit("FROM", 1)[1]

    assert "debian:bookworm-slim" in line
    assert "COPY --from=builder /usr/local/bin/node /usr/local/bin/node" in runtime
    code = _shell_code(runtime)
    for tool in ("npm", "npx", "corepack", "yarn"):
        assert f"/usr/local/bin/{tool}" not in code and f"node_modules/{tool}" not in code, tool
    assert "useradd --uid 1000" in code


def test_the_transcriber_carries_the_nodejs_licence() -> None:
    notices = ROOT / "lma-websocket-transcriber-stack" / "source" / "app" / "notices"
    text = (notices / "NODEJS-LICENSE").read_text()

    assert text.startswith("Node.js is licensed for use as follows:")
    assert "ARG NODEJS_LICENSE_VERSION=v" in TRANSCRIBER_DOCKERFILE


def test_the_vp_installs_nodejs_without_npm_or_corepack() -> None:
    code = _shell_code(INSTALL)
    filters = code[code.index("lma-no-npm <<'FILTER'") : code.index("\nFILTER\n")]

    assert code.index("lma-no-npm <<'FILTER'") < code.index("apt-get install -y --no-install-recommends nodejs")
    for path in ("/usr/lib/node_modules/npm/*", "/usr/lib/node_modules/corepack/*", "/usr/bin/npm",
                 "/usr/bin/npx", "/usr/bin/corepack"):
        assert f"path-exclude={path}\n" in filters + "\n", path
    assert 'for tool in npm npx corepack; do' in code


def test_the_vp_build_uses_a_pinned_npm_that_it_deletes() -> None:
    code = _shell_code(VP_DOCKERFILE)

    assert re.search(r"ARG LMA_BUILD_NPM_INTEGRITY=sha512-[A-Za-z0-9+/=]{88}", VP_DOCKERFILE)
    assert '"https://registry.npmjs.org/npm/-/npm-${LMA_BUILD_NPM_VERSION}.tgz"' in code
    assert 'openssl dgst -sha512 -binary /tmp/lma-npm/npm.tgz' in code
    step = code[code.index("mkdir -p /tmp/lma-npm/bin") :]
    step = step[: step.index("chown -R appuser:appuser /srv")]
    assert step.rstrip().endswith("mkdir -p /srv/cloakbrowser-profiles; \\")
    assert "rm -rf /tmp/lma-npm; \\" in step
    # Only the development build keeps npm.
    assert 'if [ "${LMA_VP_DEV_DEPENDENCIES}" = keep ]; then \\\n      mv /tmp/lma-npm/package' in code


def test_development_only_tools_are_dev_dependencies() -> None:
    """nodemon serves only `npm run dev:watch`, which the entrypoint runs in DEV_MODE on the
    development build (LMA_VP_DEV_DEPENDENCIES=keep); the published image prunes devDependencies."""
    package = json.loads((VP_BACKEND / "package.json").read_text())
    assert "nodemon" not in package["dependencies"]
    assert "nodemon" in package["devDependencies"]
    assert [name for name, script in package["scripts"].items() if "nodemon" in script] == ["dev:watch"]
    lock = json.loads((VP_BACKEND / "package-lock.json").read_text())
    assert "nodemon" not in lock["packages"][""]["dependencies"]
    assert lock["packages"]["node_modules/nodemon"].get("dev") is True
    # Nothing the VP runs in an ECS task or a MicroVM imports or starts it.
    for path in (VP_BACKEND / "src").glob("*.ts"):
        text = path.read_text()
        assert "from 'nodemon'" not in text and "require('nodemon')" not in text, path.name
    runs = [line for line in _shell_code(ENTRYPOINT).splitlines() if re.search(r"^\s*(npx\s+)?nodemon\b", line)]
    assert runs == []


def test_nothing_the_vp_runs_calls_npm_or_npx() -> None:
    src = VP_BACKEND / "src"
    for path in src.glob("*.ts"):
        if path.name.endswith(".test.ts"):
            continue
        text = path.read_text()
        assert "command: 'npx'" not in text and "spawn('npx'" not in text and "spawn('npm'" not in text, path.name
    package = json.loads((VP_BACKEND / "package.json").read_text())
    assert package["dependencies"]["chrome-devtools-mcp"][0].isdigit()
    # The entrypoint calls npm only in DEV_MODE, which the development build serves.
    calls = [line for line in _shell_code(ENTRYPOINT).splitlines() if re.search(r"^\s*(npm|npx) ", line)]
    assert calls == ["    npm run dev:watch"]
