FROM ubuntu:26.04

SHELL ["/bin/bash", "-o", "pipefail", "-c"]

ARG DEBIAN_FRONTEND=noninteractive
ARG INSTALL_MODE="stable"
ARG PANELVER=""
ARG PANEL_EDITION="cn"
ENV TZ=Asia/Shanghai

LABEL org.opencontainers.image.version="${PANELVER}" \
    org.opencontainers.image.source="https://github.com/okxlin/docker-1panel" \
    org.opencontainers.image.description="1Panel V2 Cloud-Native Edition Docker Image" \
    org.opencontainers.image.title="1Panel V2" \
    org.opencontainers.image.vendor="okxlin"

RUN apt_install_with_retry() { \
    local attempt=1; \
    local max_attempts=5; \
    while [ "$attempt" -le "$max_attempts" ]; do \
        if apt-get -o Acquire::Retries=3 update && \
            apt-get -o Acquire::Retries=3 upgrade -y && \
            apt-get -o Acquire::Retries=3 install -y --no-install-recommends "$@"; then \
            return 0; \
        fi; \
        if [ "$attempt" -eq "$max_attempts" ]; then \
            echo "apt package installation failed after ${max_attempts} attempts." >&2; \
            return 1; \
        fi; \
        echo "apt package installation failed; refreshing package lists and retrying (${attempt}/${max_attempts})..." >&2; \
        rm -rf /var/lib/apt/lists/*; \
        sleep $((attempt * 5)); \
        attempt=$((attempt + 1)); \
    done; \
} && \
    apt_install_with_retry \
    curl wget tar unzip zip git sudo gnupg sqlite3 tzdata openssh-client \
    expect ca-certificates lsb-release python3 && \
    ln -snf /usr/share/zoneinfo/$TZ /etc/localtime && echo $TZ > /etc/timezone && \
    curl -fsSL https://download.docker.com/linux/ubuntu/gpg -o /tmp/docker.gpg.asc && \
    gpg --batch --show-keys --with-colons /tmp/docker.gpg.asc | awk -F: '$1 == "fpr" { print $10; exit }' | grep -qx "9DC858229FC7DD38854AE2D88D81803C0EBFCD88" && \
    gpg --dearmor -o /usr/share/keyrings/docker-archive-keyring.gpg /tmp/docker.gpg.asc && \
    rm -f /tmp/docker.gpg.asc && \
    echo "deb [arch=$(dpkg --print-architecture) signed-by=/usr/share/keyrings/docker-archive-keyring.gpg] https://download.docker.com/linux/ubuntu $(lsb_release -cs) stable" > /etc/apt/sources.list.d/docker.list && \
    apt_install_with_retry docker-ce-cli docker-compose-plugin supervisor && \
    case "$(dpkg --print-architecture)" in \
        amd64) apt_install_with_retry libvirt-clients qemu-utils ;; \
        arm64) apt_install_with_retry libvirt-clients qemu-utils qemu-efi-aarch64 ;; \
    esac && \
    printf '%s\n' '#!/bin/sh' 'exec docker compose "$@"' > /usr/local/bin/docker-compose && \
    chmod +x /usr/local/bin/docker-compose && \
    ln -sf /usr/local/bin/docker-compose /usr/bin/docker-compose && \
    rm -rf /var/lib/apt/lists/*

WORKDIR /app

COPY ./1pctl /app/1pctl.custom
COPY ./install-v2.override.sh /app/install-v2.override.sh
COPY ./entrypoint.sh /usr/local/bin/entrypoint.sh
COPY --chmod=755 ./service /usr/local/bin/service
COPY --chmod=755 ./setup-ssh.py /usr/local/bin/setup-ssh.py
COPY --chmod=755 ./backup-check /usr/local/bin/1panel-backup-check
COPY ./supervisord.conf /etc/1panel/supervisord.conf

RUN chmod +x /usr/local/bin/entrypoint.sh && \
    chmod +x /app/install-v2.override.sh && \
    if [ -z "$PANELVER" ]; then \
    VERSION_FILE="$(mktemp)" && \
    curl -fsSL --retry 5 --retry-all-errors --retry-max-time 120 --remove-on-error \
        --output "$VERSION_FILE" "https://resource.fit2cloud.com/1panel/package/v2/${INSTALL_MODE}/latest" && \
    PANELVER=$(cat "$VERSION_FILE") && \
    rm -f "$VERSION_FILE"; \
    fi && \
    ARCH=$(dpkg --print-architecture) && \
    if [ "$ARCH" = "armhf" ]; then ARCH="armv7"; fi && \
    if [ "$ARCH" = "ppc64el" ]; then ARCH="ppc64le"; fi && \
    PKG_NAME="1panel-${PANELVER}-linux-${ARCH}.tar.gz" && \
    PKG_URL="https://resource.fit2cloud.com/1panel/package/v2/${INSTALL_MODE}/${PANELVER}/release/${PKG_NAME}" && \
    echo "Downloading ${PKG_URL}..." && \
    curl -fsSL --retry 5 --retry-all-errors --retry-max-time 120 --remove-on-error \
        -o package.tar.gz "$PKG_URL" && \
    if [ "$ARCH" = "armv7" ]; then \
    tar -xzf package.tar.gz --strip-components 1 --to-command='target="/app/$TAR_FILENAME"; mkdir -p "$(dirname "$target")"; cat > "$target"; chmod "$TAR_MODE" "$target"' ; \
    else \
    tar zxvf package.tar.gz --strip-components 1; \
    fi && \
    rm package.tar.gz && \
    mv /app/1pctl.custom /app/1pctl && \
    sed -i "s|ORIGINAL_VERSION=.*|ORIGINAL_VERSION=${PANELVER}|g" /app/1pctl && \
    sed -i "s|^PANEL_EDITION=.*|PANEL_EDITION=${PANEL_EDITION}|g" /app/1pctl && \
    chmod +x 1pctl && \
    bash install-v2.override.sh && \
    rm -rf /app/*

COPY ./initialize-databases.py /app/initialize-databases.py

# Give each platform an independent loopback for concurrent Core startup on port 10086.
# Remove the build-time SSH identity and Agent IPC in this same layer. New data regenerates SSH keys at runtime.
RUN --network=none mkdir -p /opt/1panel/tmp /opt/1panel/db /opt/1panel/log && \
    mkdir -p /usr/share/1panel-default && \
    echo "Pre-generating database..." && \
    python3 /app/initialize-databases.py && \
    if [ -f /opt/1panel/db/core.db ] && [ -f /opt/1panel/db/agent.db ]; then \
    echo "Database generated successfully." && \
    sqlite3 /opt/1panel/db/agent.db \
        "DELETE FROM root_certs WHERE name='id_ed25519_1panel' AND private_key_path='/root/.ssh/id_ed25519_1panel' AND public_key_path='/root/.ssh/id_ed25519_1panel.pub'; DELETE FROM migrations WHERE id='20250905-init-local-ssh'; UPDATE settings SET value='' WHERE key='LocalSSHConn';" && \
    test "$(sqlite3 /opt/1panel/db/agent.db 'SELECT COUNT(*) FROM root_certs;')" = 0 && \
    test ! -L /root/.ssh && \
    if [ -d /root/.ssh ]; then \
        rm -f /root/.ssh/id_ed25519_1panel /root/.ssh/id_ed25519_1panel.pub /root/.ssh/authorized_keys && \
        rmdir /root/.ssh; \
    fi && \
    test ! -e /root/.ssh && \
    rm -f /etc/1panel/agent.sock && \
    test ! -e /etc/1panel/agent.sock && \
    mv /opt/1panel/* /usr/share/1panel-default/ && \
    rm -rf /opt/1panel/*; \
    else \
    echo "Error: Database generation failed. Core log:" && \
    cat /opt/1panel/log/* || true && \
    exit 1; \
    fi && \
    rm -rf /app/*

WORKDIR /
EXPOSE 10086
VOLUME ["/var/run/docker.sock", "/opt"]
CMD ["/usr/local/bin/entrypoint.sh"]
