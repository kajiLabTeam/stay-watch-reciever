#!/bin/bash
set -euo pipefail

REPO_DIR="$(cd "$(dirname "$0")/.." && pwd)"
VENV_DIR="$REPO_DIR/.venv"
SYSTEMD_DIR=/etc/systemd/system
UNITS=(
    stay-watch-scan.service
    stay-watch-scan.timer
    stay-watch-post.service
    stay-watch-post.timer
)
APT_PACKAGES=(
    python3-venv
    build-essential
    libglib2.0-dev
    pkg-config
)

sudo apt-get update
sudo apt-get install -y "${APT_PACKAGES[@]}"

if [[ ! -d "$VENV_DIR" ]]; then
    python3 -m venv "$VENV_DIR"
fi

"$VENV_DIR/bin/pip" install --upgrade pip
"$VENV_DIR/bin/pip" install -r "$REPO_DIR/requirements.txt"

for unit in "${UNITS[@]}"; do
    sed "s|__REPO_DIR__|$REPO_DIR|g" "$REPO_DIR/systemd/$unit" \
        | sudo tee "$SYSTEMD_DIR/$unit" > /dev/null
    sudo chmod 644 "$SYSTEMD_DIR/$unit"
done

# journal を永続化する（既定では再起動で消え、Bluetooth 障害の調査ができなかったため）
if [[ ! -d /var/log/journal ]]; then
    sudo mkdir -p /var/log/journal
    sudo systemd-tmpfiles --create --prefix /var/log/journal
    sudo systemctl restart systemd-journald
fi

sudo systemctl daemon-reload
sudo systemctl enable --now stay-watch-scan.timer stay-watch-post.timer

echo
echo "Installed. Useful commands:"
echo "  systemctl list-timers 'stay-watch-*'"
echo "  journalctl -u stay-watch-scan.service -u stay-watch-post.service -f"
