#!/usr/bin/env bash
# Cloud Studio (云端工作室) — Linux server installer & first-admin bootstrap helper.
# Review all settings in /etc/cloud-studio/*.json before starting services in production.
set -euo pipefail

INSTALL_DIR="${CLOUD_STUDIO_HOME:-/opt/cloud-studio}"
CONFIG_DIR="/etc/cloud-studio"
DATA_DIR="/var/lib/cloud-studio"
REPO_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")/../.." && pwd)"

if [[ "${EUID}" -ne 0 ]]; then
  echo "Please run as root (e.g. sudo bash server/scripts/install.sh)." >&2
  exit 1
fi

echo "==> Creating service accounts and directories..."
id -u cloud-studio-gw >/dev/null 2>&1 || useradd --system --no-create-home --shell /usr/sbin/nologin cloud-studio-gw
id -u cloud-studio-relay >/dev/null 2>&1 || useradd --system --no-create-home --shell /usr/sbin/nologin cloud-studio-relay

install -d -m 0755 "${INSTALL_DIR}" "${CONFIG_DIR}" "${CONFIG_DIR}/enabled.d" "${CONFIG_DIR}/certs"
install -d -m 0750 -o cloud-studio-gw -g cloud-studio-gw "${DATA_DIR}"
install -d -m 0750 -o cloud-studio-relay -g cloud-studio-relay "${DATA_DIR}/pc-relay"
install -d -m 0750 -o root -g root /var/lib/cloud-studio-manager /var/lib/cloud-studio-isolated

echo "==> Syncing server/ and pc-bridge/ into ${INSTALL_DIR}..."
rm -rf "${INSTALL_DIR}/server" "${INSTALL_DIR}/pc-bridge"
cp -a "${REPO_DIR}/server" "${INSTALL_DIR}/server"
cp -a "${REPO_DIR}/pc-bridge" "${INSTALL_DIR}/pc-bridge"

echo "==> Setting up Python virtual environment..."
python3 -m venv "${INSTALL_DIR}/.venv"
"${INSTALL_DIR}/.venv/bin/pip" install --upgrade pip >/dev/null
"${INSTALL_DIR}/.venv/bin/pip" install -r "${INSTALL_DIR}/server/gateway/requirements.txt" -r "${INSTALL_DIR}/pc-bridge/relay/requirements.txt"

echo "==> Installing example configuration files (never overwriting existing configs)..."
if [[ ! -f "${CONFIG_DIR}/gateway.json" ]]; then
  cp "${REPO_DIR}/config/gateway.example.json" "${CONFIG_DIR}/gateway.json"
  chown root:cloud-studio-gw "${CONFIG_DIR}/gateway.json"
  chmod 0640 "${CONFIG_DIR}/gateway.json"
fi
if [[ ! -f "${CONFIG_DIR}/manager.json" ]]; then
  cp "${REPO_DIR}/config/manager.example.json" "${CONFIG_DIR}/manager.json"
  chmod 0600 "${CONFIG_DIR}/manager.json"
fi
if [[ ! -f "${CONFIG_DIR}/catalog.json" ]]; then
  cp "${REPO_DIR}/config/catalog.example.json" "${CONFIG_DIR}/catalog.json"
  chmod 0644 "${CONFIG_DIR}/catalog.json"
fi

echo "==> Installing systemd units..."
cp "${REPO_DIR}/config/systemd/"* /etc/systemd/system/
systemctl daemon-reload

echo ""
echo "Installation complete! Next steps:"
echo "  1. Edit ${CONFIG_DIR}/gateway.json and ${CONFIG_DIR}/manager.json with your HTTPS domain & real internal secrets."
echo "  2. Bootstrap your first administrator account:"
echo "       sudo -u cloud-studio-gw ${INSTALL_DIR}/.venv/bin/python ${INSTALL_DIR}/server/gateway/cli.py \\"
echo "         --db ${DATA_DIR}/gateway.sqlite3 add-account \\"
echo "         --username admin --display-name 'Studio Admin' --instance primary --role admin --protected"
echo "  3. Enable and start services:"
echo "       systemctl enable --now cloud-studio-gateway cloud-studio-manager.socket cloud-studio-pc-relay cloud-studio-inventory.timer"
