#!/usr/bin/env bash
# =============================================================================
# InvestYo Quant Platform — GCP Compute Engine Bootstrap Script
# =============================================================================
# Usage:
#   1. Create a GCP VM:
#        gcloud compute instances create investyo-vm \
#          --zone=us-east4-c \
#          --machine-type=e2-medium \
#          --image-family=ubuntu-2404-lts-amd64 \
#          --image-project=ubuntu-os-cloud \
#          --boot-disk-size=30GB \
#          --tags=investyo-server
#
#   2. SSH into the VM and run this script:
#        gcloud compute scp deploy/setup_gcp_vm.sh investyo-vm:~ --zone=us-east4-c
#        gcloud compute ssh investyo-vm --zone=us-east4-c
#        chmod +x setup_gcp_vm.sh && sudo bash setup_gcp_vm.sh
#
# Prerequisites:
#   - .env file must be SCP'd separately (contains secrets)
#   - Git repo access must be configured (SSH key or HTTPS token)
# =============================================================================
set -euo pipefail

INSTALL_DIR="/opt/investyo"
SERVICE_USER="investyo"
REPO_URL="https://github.com/kevinmarko/Stockpy.git"
PYTHON_VERSION="3.12"

echo "=========================================="
echo " InvestYo Cloud VPS Bootstrap"
echo "=========================================="

# ─── 1. System Dependencies ──────────────────────────────────────────────────
echo "[1/8] Installing system dependencies..."
apt-get update -qq
apt-get install -y -qq \
    software-properties-common \
    python${PYTHON_VERSION} \
    python${PYTHON_VERSION}-venv \
    python${PYTHON_VERSION}-dev \
    git \
    curl \
    ufw \
    sqlite3 \
    caddy \
    jq \
    nodejs \
    npm

# ─── 2. Create Service User ──────────────────────────────────────────────────
echo "[2/8] Creating service user '${SERVICE_USER}'..."
if ! id -u "${SERVICE_USER}" &>/dev/null; then
    useradd --system --create-home --shell /bin/bash "${SERVICE_USER}"
fi

# ─── 3. Copy Repository ─────────────────────────────────────────────────────
echo "[3/8] Extracting repository to ${INSTALL_DIR}..."
if [ ! -d "${INSTALL_DIR}" ]; then
    mkdir -p "${INSTALL_DIR}"
fi
tar -xzf /tmp/investyo.tar.gz -C "${INSTALL_DIR}"

# deploy/crontab.txt's jobs all redirect into logs/ (and one backs up into
# backups/) via `>>` — a shell append-redirect fails outright (job never
# runs) if its target directory doesn't exist yet, so these must exist
# before cron ever fires the first job.
mkdir -p "${INSTALL_DIR}/logs" "${INSTALL_DIR}/backups"

chown -R "${SERVICE_USER}:${SERVICE_USER}" "${INSTALL_DIR}"

# LOCAL_DATA_ROOT (settings.py default ~/.stockpy_local: the DB, OUTPUT_DIR,
# models, logs) for the service user. The systemd units list it in
# ReadWritePaths (ProtectSystem=strict makes the rest of /home read-only) and
# deploy/crontab.txt's backup reads the DB from it, so it must exist before
# the units start.
SERVICE_HOME="$(getent passwd "${SERVICE_USER}" | cut -d: -f6)"
sudo -u "${SERVICE_USER}" mkdir -p "${SERVICE_HOME}/.stockpy_local"
if [ "${SERVICE_HOME}" != "/home/${SERVICE_USER}" ]; then
    echo "WARNING: ${SERVICE_USER}'s home is ${SERVICE_HOME}, not /home/${SERVICE_USER}:"
    echo "         edit ReadWritePaths in deploy/investyo-*.service to match."
fi

# ─── 4. Python Virtual Environment & Webapp Build ────────────────────────────
# Uses uv (https://astral.sh/uv) instead of stdlib venv + pip — same .venv
# layout, but installs run in seconds instead of minutes. Installed system-wide
# (UV_INSTALL_DIR=/usr/local/bin, run as root before the sudo -u switch below)
# so it's on PATH for ${SERVICE_USER} too. --seed keeps a real pip inside
# .venv (uv venvs are pip-less by default) as a fallback for any ad-hoc
# `.venv/bin/pip install X` an operator runs by hand later.
echo "[4/8] Setting up Python virtual environment..."
if ! command -v uv >/dev/null 2>&1; then
    curl -LsSf https://astral.sh/uv/install.sh | env UV_INSTALL_DIR="/usr/local/bin" sh
fi
cd "${INSTALL_DIR}"
sudo -u "${SERVICE_USER}" uv venv .venv --python "${PYTHON_VERSION}" --seed
sudo -u "${SERVICE_USER}" uv pip install --python .venv/bin/python3 -r requirements.txt -q
# Ensure MCP SDK with SSE support is installed
sudo -u "${SERVICE_USER}" uv pip install --python .venv/bin/python3 "mcp[sse]" -q

echo "Building React Webapp..."
cd "${INSTALL_DIR}/webapp"
sudo -u "${SERVICE_USER}" npm install
sudo -u "${SERVICE_USER}" npm run build

# ─── 5. Firewall Configuration ───────────────────────────────────────────────
echo "[5/8] Configuring firewall (UFW)..."
ufw --force reset
ufw default deny incoming
ufw default allow outgoing
ufw allow 22/tcp      comment "SSH"
ufw allow 443/tcp     comment "HTTPS (Caddy reverse proxy)"
ufw allow 8080/tcp    comment "MCP SSE endpoint"
ufw --force enable

# Also create the GCP firewall rule (idempotent)
echo "  → NOTE: Run this from your LOCAL machine to open GCP firewall:"
echo "    gcloud compute firewall-rules create allow-investyo \\"
# Allow port 8602 for custom direct API client calls if needed, though Caddy proxying handles HTTPS on 443
echo "      --allow tcp:443,tcp:8080 \\"
echo "      --target-tags=investyo-server \\"
echo "      --description='InvestYo HTTPS + MCP SSE'"

# ─── 6. Caddy Reverse Proxy ──────────────────────────────────────────────────
echo "[6/8] Configuring Caddy reverse proxy..."
DOMAIN_NAME="${DOMAIN_NAME:-}"
if [ -n "$DOMAIN_NAME" ]; then
    echo "Configuring Caddy for domain: ${DOMAIN_NAME}"
    cat > /etc/caddy/Caddyfile << CADDY_EOF
${DOMAIN_NAME} {
    # Serve compiled React PWA frontend
    root * ${INSTALL_DIR}/webapp/dist
    file_server

    # Pilots API Proxy
    handle /api/* {
        reverse_proxy localhost:8602
    }

    # Default fallback to index.html (client-side routing)
    try_files {path} /index.html
}
CADDY_EOF
else
    echo "No DOMAIN_NAME set. Configuring Caddy with self-signed certificate (internal TLS)."
    cat > /etc/caddy/Caddyfile << CADDY_EOF
:443 {
    # Serve compiled React PWA frontend
    root * ${INSTALL_DIR}/webapp/dist
    file_server

    # Pilots API Proxy
    handle /api/* {
        reverse_proxy localhost:8602
    }

    # Default fallback to index.html (client-side routing)
    try_files {path} /index.html

    tls internal
}
CADDY_EOF
fi

systemctl restart caddy
systemctl enable caddy

# ─── 7. Install Systemd Services ─────────────────────────────────────────────
echo "[7/8] Installing systemd services..."
cp "${INSTALL_DIR}/deploy/investyo-mcp.service" /etc/systemd/system/
cp "${INSTALL_DIR}/deploy/investyo-daemon.service" /etc/systemd/system/

systemctl daemon-reload
systemctl enable investyo-mcp investyo-daemon
systemctl start investyo-mcp investyo-daemon

# ─── 8. Install Cron Jobs ────────────────────────────────────────────────────
echo "[8/8] Installing cron jobs..."
sudo -u "${SERVICE_USER}" crontab "${INSTALL_DIR}/deploy/crontab.txt"

echo ""
echo "=========================================="
echo " ✅ InvestYo Cloud VPS Bootstrap Complete"
echo "=========================================="
echo ""
echo " Services:"
echo "   MCP Server:          systemctl status investyo-mcp"
# Added reference for daemon service
echo "   Orchestrator Daemon: systemctl status investyo-daemon"
echo ""
echo " IMPORTANT: Copy your .env file to the VM:"
echo "   gcloud compute scp .env investyo-vm:${INSTALL_DIR}/.env --zone=us-east4-c"
echo "   ssh investyo-vm 'chmod 600 ${INSTALL_DIR}/.env && chown ${SERVICE_USER} ${INSTALL_DIR}/.env'"
echo "   Then restart both services: they read ${INSTALL_DIR}/.env (EnvironmentFile=),"
echo "   so they cannot start until it exists:"
echo "   systemctl restart investyo-mcp investyo-daemon"
echo ""
echo " To check logs:"
echo "   journalctl -u investyo-mcp -f"
echo "   journalctl -u investyo-daemon -f"
echo ""
