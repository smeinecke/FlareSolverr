# Global ARG for the custom Chromium image; must be before all FROM to be usable in FROM.
ARG CHROMIUM_STEALTH_IMAGE=ghcr.io/smeinecke/chromium-stealth:latest

FROM python:3.13-slim-trixie AS dummy-packages

# Keep the current workaround until all target arches are validated without it.
RUN apt-get update \
    && apt-get install -y --no-install-recommends equivs \
    && equivs-control libgl1-mesa-dri \
    && printf 'Section: misc\nPriority: optional\nStandards-Version: 3.9.2\nPackage: libgl1-mesa-dri\nVersion: 99.0.0\nDescription: Dummy package for libgl1-mesa-dri\n' >> libgl1-mesa-dri \
    && equivs-build libgl1-mesa-dri \
    && mv libgl1-mesa-dri_*.deb /libgl1-mesa-dri.deb \
    && equivs-control adwaita-icon-theme \
    && printf 'Section: misc\nPriority: optional\nStandards-Version: 3.9.2\nPackage: adwaita-icon-theme\nVersion: 99.0.0\nDescription: Dummy package for adwaita-icon-theme\n' >> adwaita-icon-theme \
    && equivs-build adwaita-icon-theme \
    && mv adwaita-icon-theme_*.deb /adwaita-icon-theme.deb \
    && rm -rf /var/lib/apt/lists/*

FROM python:3.13-slim-trixie AS python-deps

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1

# Install uv for the correct target architecture (pinned version)
ARG TARGETARCH
RUN --mount=type=cache,target=/var/cache/apt,sharing=locked \
    --mount=type=cache,target=/var/lib/apt/lists,sharing=locked \
    apt-get update && apt-get install -y --no-install-recommends curl ca-certificates \
    && case "${TARGETARCH}" in \
        amd64) UV_ARCH="x86_64-unknown-linux-gnu" ;; \
        arm64) UV_ARCH="aarch64-unknown-linux-gnu" ;; \
        arm) UV_ARCH="armv7-unknown-linux-gnueabihf" ;; \
        386) UV_ARCH="i686-unknown-linux-gnu" ;; \
        *) UV_ARCH="x86_64-unknown-linux-gnu" ;; \
    esac \
    && curl -sL "https://github.com/astral-sh/uv/releases/download/0.10.8/uv-${UV_ARCH}.tar.gz" | tar xz -C /usr/local/bin --strip-components=1 \
    && chmod +x /usr/local/bin/uv /usr/local/bin/uvx

WORKDIR /app

# Preserve repo layout so the editable install still points at /app/src.
COPY pyproject.toml uv.lock README.md ./
COPY src ./src

# Create the virtualenv and install locked, non-dev dependencies.
RUN --mount=type=cache,target=/root/.cache/uv,sharing=locked \
    uv sync --frozen --no-dev \
    && rm -rf /tmp/*

# ---------------------------------------------------------------------------
# Custom Chromium stage (amd64 / arm64 only - built separately).
# Must be defined BEFORE the final stage so COPY --from=custom-chrome works.
# The ARG was declared globally at the top of this file.
# ---------------------------------------------------------------------------
FROM ${CHROMIUM_STEALTH_IMAGE} AS custom-chrome

# Copy patched binaries out to a staging dir. If the stealth image doesn't
# have /opt/chromium/chrome (e.g. a placeholder image), the dir stays empty
# and the final stage falls back to the Debian chromium package.
RUN mkdir -p /opt/chromium-dist && \
    if [ -f /opt/chromium/chrome ]; then \
        cp -r /opt/chromium/. /opt/chromium-dist/; \
    fi

# ---------------------------------------------------------------------------
# Final runtime image
# ---------------------------------------------------------------------------
FROM python:3.13-slim-trixie

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    HOME=/app \
    PATH=/app/.venv/bin:$PATH \
    PYTHONPATH=/app/src

WORKDIR /app

COPY --from=dummy-packages /libgl1-mesa-dri.deb /adwaita-icon-theme.deb /

# apt-get upgrade is intentional: pull Debian security updates for base-image
# packages too, so rebuilds are not limited to the install list below.
RUN --mount=type=cache,target=/var/cache/apt,sharing=locked \
    --mount=type=cache,target=/var/lib/apt/lists,sharing=locked \
    dpkg -i /libgl1-mesa-dri.deb /adwaita-icon-theme.deb \
    && apt-get update \
    && apt-get upgrade -y --no-install-recommends \
    && apt-get install -y --no-install-recommends \
        chromium \
        chromium-driver \
        xvfb \
        dumb-init \
        xauth \
        fonts-liberation2 \
        fonts-crosextra-carlito \
        fonts-crosextra-caladea \
    && apt-get purge -y fonts-dejavu-core fonts-dejavu-mono \
    && rm -f /libgl1-mesa-dri.deb /adwaita-icon-theme.deb \
    && rm -f /usr/lib/*-linux-gnu/libmfxhw* \
    && rm -f /usr/lib/*-linux-gnu/mfx/* \
    && useradd --home-dir /app --shell /bin/sh flaresolverr \
    && mkdir -p /config "/app/.config/chromium/Crash Reports/pending" \
    && cp /usr/bin/chromedriver /app/chromedriver \
    && chown -R flaresolverr:flaresolverr /config /app

# Windows font coherence (issue #239): the browser claims a Windows desktop
# identity, so font resolution must produce Windows-plausible metrics. The
# config maps Windows core-font names to their metric-compatible libre clones
# (installed above) and resolves generics to the same set. DejaVu is purged
# above - it exists on essentially no real Windows installation and its
# presence is a Linux tell. Mirrors chromium-patches/Dockerfile.runtime.
COPY chromium-patches/fonts-windows-coherence.conf /etc/fonts/conf.d/99-windows-coherence.conf
RUN fc-cache -f >/dev/null 2>&1 || true

# Conditionally install custom Chromium binaries at build time.
# For amd64/arm64 the custom-chrome stage contains /opt/chromium-dist with
# patched binaries; for 386/armv7 the directory is empty and Debian's
# chromium remains in place.
COPY --from=custom-chrome /opt/chromium-dist/ /opt/chromium-dist/
RUN mkdir -p /opt/chromium /usr/lib/chromium && \
    if [ -f /opt/chromium-dist/chrome ]; then \
        cp -r /opt/chromium-dist/* /usr/lib/chromium/ && \
        ln -sf /usr/lib/chromium/chrome /usr/bin/chromium && \
        ln -sf /usr/lib/chromium/chromedriver /usr/bin/chromedriver && \
        cp /usr/lib/chromium/chromedriver /app/chromedriver && \
        cp /opt/chromium-dist/.stealth-patched /opt/chromium/.stealth-patched 2>/dev/null || touch /opt/chromium/.stealth-patched && \
        cp /opt/chromium/.stealth-patched /usr/lib/chromium/.stealth-patched && \
        cp /opt/chromium-dist/.stealth-manifest.json /usr/lib/chromium/.stealth-manifest.json 2>/dev/null || true; \
        rm -rf /opt/chromium-dist; \
    else \
        ln -sf /usr/bin/chromium /usr/lib/chromium/chrome; \
    fi \
    && test -x /usr/lib/chromium/chrome

# Keep one stable default path: the custom build uses the patched binary
# above, while other architectures get the distro Chromium fallback.
ENV CHROME_EXE_PATH=/usr/lib/chromium/chrome

VOLUME /config

COPY --from=python-deps --chown=flaresolverr:flaresolverr /app/.venv /app/.venv
COPY --chown=flaresolverr:flaresolverr pyproject.toml /app/pyproject.toml
COPY --chown=flaresolverr:flaresolverr src /app/src

USER flaresolverr

EXPOSE 8191
EXPOSE 8192

ENTRYPOINT ["/usr/bin/dumb-init", "--"]
CMD ["python", "-u", "-m", "flaresolverr.flaresolverr"]

# Local build
# docker build -t ngosang/flaresolverr:3.4.6 .
# docker run -p 8191:8191 ngosang/flaresolverr:3.4.6

# Multi-arch build
# docker run --rm --privileged multiarch/qemu-user-static --reset -p yes
# docker buildx create --use
# docker buildx build -t ngosang/flaresolverr:3.4.6 --platform linux/386,linux/amd64,linux/arm/v7,linux/arm64/v8 .
#   add --push to publish in DockerHub

# Test multi-arch build
# docker run --rm --privileged multiarch/qemu-user-static --reset -p yes
# docker buildx create --use
# docker buildx build -t ngosang/flaresolverr:3.4.6 --platform linux/arm/v7 --load .
# docker run -p 8191:8191 --platform linux/arm/v7 ngosang/flaresolverr:3.4.6
