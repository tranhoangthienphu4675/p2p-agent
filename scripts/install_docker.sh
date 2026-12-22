#!/bin/bash
# Install Docker Engine inside WSL2 Ubuntu from Docker's apt repository.
# Usage: sudo bash scripts/install_docker.sh
set -euo pipefail

if [[ $EUID -ne 0 || -z "${SUDO_USER:-}" ]]; then
    echo "Run with sudo from your normal account: sudo bash scripts/install_docker.sh" >&2
    exit 1
fi

apt-get update
apt-get install -y ca-certificates curl
install -m 0755 -d /etc/apt/keyrings
curl -fsSL https://download.docker.com/linux/ubuntu/gpg -o /etc/apt/keyrings/docker.asc
chmod a+r /etc/apt/keyrings/docker.asc
. /etc/os-release
echo "deb [arch=$(dpkg --print-architecture) signed-by=/etc/apt/keyrings/docker.asc] https://download.docker.com/linux/ubuntu $VERSION_CODENAME stable" \
    > /etc/apt/sources.list.d/docker.list
apt-get update
apt-get install -y docker-ce docker-ce-cli containerd.io docker-buildx-plugin docker-compose-plugin

# Members of the docker group have root-equivalent access to this distro.
usermod -aG docker "$SUDO_USER"

# The Docker service needs systemd, which WSL enables through /etc/wsl.conf.
if ! grep -qs '^systemd=true' /etc/wsl.conf; then
    if grep -qs '^\[boot\]' /etc/wsl.conf; then
        sed -i '/^\[boot\]/a systemd=true' /etc/wsl.conf
    else
        printf '\n[boot]\nsystemd=true\n' >> /etc/wsl.conf
    fi
fi

echo "Done. In Windows PowerShell run 'wsl --shutdown', then reopen Ubuntu."
