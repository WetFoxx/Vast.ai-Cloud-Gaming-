# Only the separately built GEM test OCI containing this revision's lifecycle.
# Use the narrow context described in docs/GEM-PLASMA.md. No published default.
ARG GEM_BASE
FROM ${GEM_BASE}
ARG GEM_BASE
USER root
LABEL org.opencontainers.image.base.name="${GEM_BASE}" org.vastgame.desktop="plasma-5.27-x11-preview"
RUN set -eu; test -f /opt/gem-next/gem_r0_lifecycle/plasma.py; \
    test -f /opt/vastgame/gem-test/agent.pyz; test "$(id -u user):$(id -g user)" = "1000:100"; \
    apt-get update -qq; DEBIAN_FRONTEND=noninteractive apt-get install -y --no-install-recommends \
      plasma-desktop plasma-workspace kwin-x11 breeze breeze-icon-theme kde-style-breeze \
      dolphin konsole ark kio-extras kdialog xdg-utils xdg-user-dirs desktop-file-utils \
      qdbus-qt5 dbus-x11 libqt5svg5 fonts-dejavu-core librsvg2-bin; \
    apt-get clean; rm -rf /var/lib/apt/lists/*
RUN --mount=type=bind,source=.,target=/tmp/desktop,readonly \
    python3 -IB /tmp/desktop/install.py && cd /opt/gem-next && \
    python3 -B -c "from gem_r0_lifecycle.plasma import installed; assert installed()"
