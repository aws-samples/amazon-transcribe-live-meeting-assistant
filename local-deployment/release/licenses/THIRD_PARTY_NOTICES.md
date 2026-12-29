# Third-party software in the LMA local deployment images

Each image of a local deployment release carries this file at
`/usr/share/doc/lma-local/THIRD_PARTY_NOTICES.md`, next to LMA's own `LICENSE`,
`NOTICE` and `THIRD-PARTY-LICENSES.txt`, the GNU GPL 2.0 and LGPL 2.1 texts
(`GPL-2.0.txt`, `LGPL-2.1.txt`) and a list of the image's Debian source packages
(`sources/debian-packages.tsv`) and FFmpeg builds (`sources/ffmpeg.txt`, and for the
`transcriber` image `sources/ffmpeg-source.txt`, its FFmpeg's source files). The ASR
image also carries `ASR_MODELS.md`, the attribution of the speech and speaker models it
holds. A release bundle carries the same files in `licenses/`, with the source lists of
every image for each platform in `licenses/sources/` and the source package of the
transcriber's FFmpeg in `licenses/sources/ffmpeg/`.

LMA's own code in these images is licensed under MIT-0 (`LICENSE`). Everything else
keeps its own licence, listed below by image. Debian packages also carry their
copyright files in `/usr/share/doc/<package>/copyright`, and npm and Python packages
keep their licence files in `node_modules/` and in their `*.dist-info` directories.

## Software that is not in the images

- **The Virtual Participant's deploy-time components** are not in the `vp` image:
  CloakBrowser's Chromium build (under the CloakBrowser Binary License, from
  https://github.com/CloakHQ/CloakBrowser), the Zoom Meeting SDK (`@zoom/meetingsdk`,
  under Zoom's API License and Terms of Use) and the Azure Communication Services
  calling SDK and its effects package (`@azure/communication-calling` and
  `@azure/communication-calling-effects`, under the Microsoft Software License Terms
  they carry), and **FFmpeg** with the Debian packages only it uses (`/opt/lma-ffmpeg`,
  built by Debian with GPL components such as libx264 and libx265, so under the GPL 2.0
  or later, `GPL-2.0.txt`; `/opt/lma-ffmpeg/DEBIAN-PACKAGES.txt` lists each package and
  version, whose source is at https://snapshot.debian.org/package/<source package>/<version>/).
  Before a release bundle starts, `./lma-local up` downloads each on your machine from
  its publisher (github.com, registry.npmjs.org, snapshot.debian.org), checks it against the
  SHA-256 pinned in `/opt/lma-components/deploy-time-components.json`, and installs it
  into a Docker volume of that machine. You use them under their publishers' terms.
- **DynamoDB Local** is not in any LMA image. The bundle names Amazon's own image,
  `public.ecr.aws/aws-dynamodb-local/aws-dynamodb-local`, pinned by digest, and each
  machine pulls it from Amazon ECR Public. It is used under the Amazon DynamoDB Local
  License Agreement that the image carries (`/home/dynamodblocal/LICENSE.txt`).

## By image

| Image | Base | Third-party software and its licences |
|---|---|---|
| `asr` | Python 3.11 on Debian 12 | sherpa-onnx (Apache-2.0), ONNX Runtime (MIT, with its ThirdPartyNotices), NumPy, websockets, py3langid (BSD-3-Clause), pydantic (MIT); the models named in `ASR_MODELS.md`, under the licences it gives (for the default bundle: CC-BY-4.0 for the speech and speaker models, MIT for the segmentation model) |
| `server` | Python 3.12 on Debian 12 | the Python packages of `local-deployment/lma/requirements.txt` and LMA's Lambda layers (Apache-2.0, MIT, BSD and PSF licences; certifi under MPL-2.0, source at https://github.com/certifi/python-certifi); the web UI, built from `lma-ai-stack/source/ui/package-lock.json` (MIT, Apache-2.0 and ISC packages, noVNC under MPL-2.0 with source at https://github.com/novnc/noVNC, elkjs under EPL-2.0 with source at https://github.com/kieler/elkjs) |
| `transcriber` | Node.js 22 on Debian 12 | the npm packages of `lma-websocket-transcriber-stack/source/app/package-lock.json` (MIT, Apache-2.0, ISC, BSD); **FFmpeg** (`/usr/local/bin/ffmpeg`), built from Debian's `ffmpeg` source package with only the components the transcriber uses and no GPL or non-free parts, so under the LGPL 2.1 or later (`LGPL-2.1.txt`); `sources/ffmpeg.txt` gives its version and build configuration |
| `vp` | Python 3.12 on Debian 13, Node.js 22 from NodeSource | the CloakBrowser wrappers (MIT; the browser itself is not included, see above); Playwright (Apache-2.0); Xvfb (MIT/X11), x11vnc (GPL-2.0), fluxbox (MIT), xdotool (BSD-3-Clause), PulseAudio (LGPL-2.1+), sox (GPL-2.0), noVNC (MPL-2.0), websockify (LGPL-3.0); fonts under the OFL-1.1, the GPL with a font exception and the IPA Font License (FFmpeg is not included, see above; `/usr/local/bin/ffmpeg` is LMA's wrapper that runs it from `/opt/lma-ffmpeg`); the other npm packages of `lma-virtual-participant-stack/backend/package-lock.json` (MIT, Apache-2.0, ISC, BSD and BlueOak licences) |

Every image also holds the Debian packages of its base image, under the licences in
their copyright files; `sources/debian-packages.tsv` lists each one with its source
package and version.

## Source code of the GPL and LGPL components

The GPL and LGPL components above are distributed in these images as binaries. Their
complete corresponding source code is the following.

- **FFmpeg in the `transcriber` image** is built by LMA
  (`lma-websocket-transcriber-stack/source/app/Dockerfile`) from Debian's `ffmpeg` source
  package, and its source is shipped with the release: a release bundle holds that
  source package in `licenses/sources/ffmpeg/`, which
  `dpkg-source -x ffmpeg_<version>.dsc` unpacks into the source tree that was built, with
  Debian's patches applied to the upstream release:
  - `ffmpeg_<upstream version>.orig.tar.xz`, the upstream FFmpeg release, which Debian
    ships unchanged (the same file is at
    `https://ffmpeg.org/releases/ffmpeg-<upstream version>.tar.xz`), and
    `ffmpeg_<upstream version>.orig.tar.xz.asc`, FFmpeg's signature of it;
  - `ffmpeg_<version>.debian.tar.xz`, Debian's patches and packaging;
  - `ffmpeg_<version>.dsc`, the source package's description, which lists the other
    three files with their SHA-256s.

  `licenses/sources/ffmpeg/SOURCE.txt`, which is also in the image at
  `/usr/share/doc/lma/ffmpeg/SOURCE.txt`, gives the version, the SHA-256s of the
  `.orig.tar.xz`, `.debian.tar.xz` and `.dsc` and the build configuration. The release
  checks that the files it ships have the SHA-256s that every platform's `transcriber`
  image names and that the `.dsc` gives. Debian also keeps
  the source package at https://snapshot.debian.org/package/ffmpeg/<version>/ . If you
  pass the images on, pass `licenses/sources/ffmpeg/` on with them.
- **Every other GPL or LGPL component** is a binary package of Debian, as Debian built
  it. Its complete corresponding source code is its Debian source package at the
  installed version, which `sources/debian-packages.tsv` names; Debian keeps each one at
  https://snapshot.debian.org/package/<source package>/<version>/ .
