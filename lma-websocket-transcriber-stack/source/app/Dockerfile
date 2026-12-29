# checkov:skip=CKV_DOCKER_2: "Health monitored by ECS target-group health check on /health/check endpoint rather than container HEALTHCHECK"
ARG NODE_VERSION=22

# First, build the project
FROM public.ecr.aws/docker/library/node:${NODE_VERSION}-bookworm AS builder

WORKDIR /app

COPY [\
    "./eslint.config.mjs",\
    "./package.json",\
    "./package-lock.json",\
    "./tsconfig.json",\
    "/app/"\
]

RUN npm ci

COPY "./src" "/app/src"

RUN npm run build

RUN npm prune --production

# The Node.js licence in notices/ is from this release; a newer node image is
# reported here, so that the text can be refreshed.
ARG NODEJS_LICENSE_VERSION=v22.24.0
RUN [ "$(node --version)" = "${NODEJS_LICENSE_VERSION}" ] \
    || echo "WARNING: node is $(node --version); notices/NODEJS-LICENSE is from ${NODEJS_LICENSE_VERSION}" >&2

# ffmpeg builder. Builds the ffmpeg program and its own shared libraries
# (libavcodec, libavformat and the others it enables) with only the features the
# mux and the key frames need, so the runtime image needs no ffmpeg packages (see
# the note in the runtime stage). The libraries are installed in
# /usr/local/lib/lma-ffmpeg, which the program finds through its RUNPATH.
#
# The source comes from Debian's own ffmpeg SOURCE PACKAGE via `apt-get source`,
# NOT from ffmpeg.org. That matters: fetching from ffmpeg.org failed in
# CodeBuild ("Failed to connect to ffmpeg.org port 443 after 131355 ms"), because
# the build environment can reach the configured Debian mirror but not arbitrary
# third-party hosts. Using the same mirror apt already uses keeps the build
# self-consistent, avoids a single-host dependency, and pins the version to the
# distro's (patched) release.
FROM public.ecr.aws/docker/library/debian:bookworm-slim AS ffmpeg-build
RUN set -eux; \
    sed -i 's/^Types: deb$/Types: deb deb-src/' /etc/apt/sources.list.d/debian.sources 2>/dev/null \
      || printf 'deb-src http://deb.debian.org/debian bookworm main\n' >> /etc/apt/sources.list; \
    apt-get update; \
    apt-get -y install --no-install-recommends \
        build-essential dpkg-dev nasm pkg-config xz-utils; \
    mkdir -p /src && cd /src; \
    apt-get source ffmpeg; \
    cd "$(find /src -maxdepth 1 -type d -name 'ffmpeg-*' | head -1)"; \
    # --disable-everything, then enable ONLY what the mux and the key frames
    # use. The mux: read fragmented MP4 + WAV, write MP4, copy H.264, encode
    # AAC. The key frames (src/videokeyframes.ts): decode H.264, scale, write
    # raw grayscale samples to a pipe and JPEGs to files. No network protocols
    # and no external libs, so the binary links no shared library beyond libc.
    ./configure \
        --disable-everything \
        --prefix=/usr/local \
        --libdir=/usr/local/lib/lma-ffmpeg --shlibdir=/usr/local/lib/lma-ffmpeg \
        --enable-shared --disable-static \
        --extra-ldflags=-Wl,-rpath,/usr/local/lib/lma-ffmpeg \
        --disable-doc --disable-debug \
        --disable-network --disable-autodetect \
        --enable-protocol=file,pipe \
        --enable-demuxer=mov,mp4,m4v,wav,concat \
        --enable-muxer=mp4,rawvideo,image2 \
        --enable-decoder=h264,aac,pcm_s16le \
        --enable-encoder=aac,mjpeg,rawvideo \
        --enable-parser=h264,aac \
        --enable-bsf=h264_mp4toannexb,extract_extradata \
        --enable-filter=aresample,anull,null,scale,format,split,showinfo \
        --disable-ffplay --disable-ffprobe; \
    make -j"$(nproc)"; \
    make install; \
    strip /usr/local/bin/ffmpeg /usr/local/lib/lma-ffmpeg/lib*.so.*; \
    rm -rf /usr/local/lib/lma-ffmpeg/pkgconfig /usr/local/include /usr/local/share/ffmpeg; \
    /usr/local/bin/ffmpeg -version; \
    # Only the C library and libm besides ffmpeg's own libraries.
    if ldd /usr/local/bin/ffmpeg /usr/local/lib/lma-ffmpeg/lib*.so.* | grep "=>" \
        | grep -v -E "/usr/local/lib/lma-ffmpeg/|/lib/[^ ]*-linux-gnu/(libc|libm)\.so"; then \
      echo "ffmpeg links a library other than its own, libc and libm" >&2; exit 1; \
    fi; \
    # The licence (LGPL 2.1 or later: no GPL or nonfree part is enabled above)
    # and the exact source it was built from, with checksums, copied into the
    # runtime image: the files `apt-get source` downloaded into /src above.
    mkdir -p /usr/local/share/doc/ffmpeg; \
    cp COPYING.LGPLv2.1 /usr/local/share/doc/ffmpeg/; \
    version="$(dpkg-parsechangelog -S Version)"; \
    upstream="${version#*:}"; upstream="${upstream%-*}"; \
    sum() { sha256sum "/src/$1" | cut -d' ' -f1; }; \
    orig="ffmpeg_${upstream}.orig.tar.xz"; \
    patches="ffmpeg_${version#*:}.debian.tar.xz"; \
    signature="${orig}.asc"; \
    dsc="ffmpeg_${version#*:}.dsc"; \
    for f in "${orig}" "${signature}" "${patches}" "${dsc}"; do test -s "/src/${f}"; done; \
    { printf '%s\n' \
        "ffmpeg in this image (/usr/local/bin/ffmpeg and its shared libraries in" \
        "/usr/local/lib/lma-ffmpeg)" "" \
        "This ffmpeg is built from the Debian source package ffmpeg ${version}, with" \
        "the configuration below, which enables no GPL or nonfree component, so it is" \
        "licensed under the GNU Lesser General Public License, version 2.1 or later" \
        "(COPYING.LGPLv2.1, beside this file). The libraries are shared libraries, and" \
        "the program loads them from /usr/local/lib/lma-ffmpeg, so they can be" \
        "replaced with libraries built from modified source." "" \
        "Its complete corresponding source code is that source package: these four" \
        "files, unpacked with dpkg-source -x ${dsc}, which applies Debian's patches" \
        "to the upstream release." "" \
        "  ${orig}" \
        "    the upstream FFmpeg ${upstream} release, which Debian ships unchanged:" \
        "    https://ffmpeg.org/releases/ffmpeg-${upstream}.tar.xz" \
        "    SHA-256 $(sum "${orig}")" \
        "  ${signature}" \
        "    the FFmpeg developers' signature of that release, SHA-256 $(sum "${signature}")" \
        "  ${patches}" \
        "    Debian's patches and packaging, SHA-256 $(sum "${patches}")" \
        "  ${dsc}" \
        "    the source package's description, SHA-256 $(sum "${dsc}")" "" \
        "Debian keeps every version of the source package at" \
        "https://snapshot.debian.org/package/ffmpeg/${version}/ ." \
        "" "Build configuration:"; \
      /usr/local/bin/ffmpeg -hide_banner -buildconf; \
    } > /usr/local/share/doc/ffmpeg/SOURCE.txt

# Now create the runtime image and copy the build artifacts into it. The runtime
# is Debian's slim image with only the Node.js program copied in from the build
# stage: the node image also holds npm, npx, corepack and yarn, which the
# transcriber does not use, and no layer of this image holds them.
FROM public.ecr.aws/docker/library/debian:bookworm-slim AS runtime

# Apply all pending Debian updates, then remove apt's downloaded package lists
# and caches. apt, dpkg and the libraries they use stay installed, with nothing
# removed around the package manager, so the package database matches the files
# in the image (`dpkg --audit` and `apt-get check` report nothing; the build
# stops otherwise).
#
# ffmpeg is NOT installed from apt: Debian's ffmpeg would add about 250 MB of
# codecs, SDL2, Vulkan and their libraries to a container that only needs a
# stream copy plus one AAC encode. ffmpeg is built in the stage above instead,
# with only those features, and copied in with its own shared libraries.
RUN set -eux; \
    apt-get update; \
    apt-get -y upgrade; \
    apt-get -y autoremove --purge; \
    apt-get -y clean; \
    test -z "$(dpkg --audit)"; \
    apt-get check; \
    rm -rf /var/lib/apt/lists/* /var/cache/apt/archives/*.deb /var/cache/debconf/*-old; \
    groupadd --gid 1000 node; \
    useradd --uid 1000 --gid node --shell /bin/bash --create-home node

WORKDIR /app
ENV NODE_ENV=production
ENV LOG_ROOT_DIR=/tmp/
ENV SERVERPORT=8080
ENV SERVERHOST=0.0.0.0
EXPOSE $SERVERPORT

COPY --from=builder /usr/local/bin/node /usr/local/bin/node
COPY --from=builder "/app/node_modules/" "/app/node_modules"
COPY --from=builder "/app/dist" "/app/dist"
# ffmpeg for the end-of-call video mux and the key frames, and its libraries.
COPY --from=ffmpeg-build /usr/local/bin/ffmpeg /usr/local/bin/ffmpeg
COPY --from=ffmpeg-build /usr/local/lib/lma-ffmpeg/ /usr/local/lib/lma-ffmpeg/
# Licence notices: ffmpeg's licence and source, Node.js's licence
# (notices/NODEJS-LICENSE, from the Node.js release the node image provides), and
# LMA's own (copies of the repository's THIRD-PARTY-LICENSES.txt, NOTICE and
# LICENSE, kept identical by lma-virtual-participant-stack/test/test_image_notices.py).
COPY --from=ffmpeg-build /usr/local/share/doc/ffmpeg/ /usr/share/doc/lma/ffmpeg/
COPY notices/ /usr/share/doc/lma/

USER node
ENTRYPOINT ["node", "/app/dist/index.js"]
