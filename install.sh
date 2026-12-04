#!/usr/bin/env bash
# Cloud Drive Sync installer
# Usage: curl -fsSL https://raw.githubusercontent.com/ciberkids/cloud-drive-sync/main/install.sh | bash
set -euo pipefail

REPO="ciberkids/cloud-drive-sync"
INSTALL_DIR="$HOME/.local/bin"
SERVICE_DIR="$HOME/.config/systemd/user"

info()  { printf '\033[1;34m[info]\033[0m  %s\n' "$*"; }
warn()  { printf '\033[1;33m[warn]\033[0m  %s\n' "$*"; }
error() { printf '\033[1;31m[error]\033[0m %s\n' "$*" >&2; exit 1; }

# ---------- detect platform ----------
# Print the name of the daemon release asset for this machine. The release
# ships Linux packages for x86_64 only, and this script installs a systemd user
# service, so any other platform stops here, before anything is downloaded.
daemon_asset_name() {
    local os arch
    os=$(uname -s)
    arch=$(uname -m)
    case "$os/$arch" in
        Linux/x86_64) echo "cloud-drive-sync-daemon-linux" ;;
        Linux/*)
            error "No Linux build for $arch: releases ship x86_64 only. See https://github.com/$REPO/wiki/Installation" ;;
        *)
            error "This installer is for Linux only (found $os). Use the DMG (macOS) or the MSI/NSIS installer (Windows): https://github.com/$REPO/releases/latest" ;;
    esac
}

# ---------- detect distro ----------
# ID first, then ID_LIKE, so derivatives (AlmaLinux, Oracle Linux, elementary
# OS, ...) get their parent's package. openSUSE (ID_LIKE "suse") gets the AppImage.
detect_distro() {
    if [ -f /etc/os-release ]; then
        local ID="" ID_LIKE="" id
        # shellcheck disable=SC1091
        . /etc/os-release
        for id in $ID $ID_LIKE; do
            case "$id" in
                fedora|rhel|centos|rocky|almalinux) echo "rpm"; return ;;
                debian|ubuntu|pop|linuxmint)        echo "deb"; return ;;
            esac
        done
    fi
    echo "other"
}

# ---------- fetch latest release tag ----------
latest_tag() {
    curl -fsSL "https://api.github.com/repos/$REPO/releases/latest" \
        | grep '"tag_name"' \
        | head -1 \
        | sed -E 's/.*"tag_name":\s*"([^"]+)".*/\1/'
}

# ---------- download a release asset ----------
# $2 is an extended regex that must match the asset's whole file name. Exactly
# one asset must match: the result never depends on the order of the assets.
download_asset() {
    local tag="$1" name_re="$2" dest="$3"
    local assets_url="https://api.github.com/repos/$REPO/releases/tags/$tag"
    local json urls count
    json=$(curl -fsSL "$assets_url") || error "Could not read the assets of release $tag"
    urls=$(printf '%s\n' "$json" \
        | grep -oE '"browser_download_url": *"[^"]+"' \
        | sed -E 's/^"browser_download_url": *"([^"]+)"$/\1/' \
        | grep -E "/${name_re}\$" || true)
    count=$(printf '%s' "$urls" | grep -c . || true)
    [ "$count" -eq 0 ] && error "Release $tag has no asset matching '$name_re'"
    [ "$count" -gt 1 ] && error "Release $tag has $count assets matching '$name_re', expected one"
    info "Downloading $urls"
    curl -fsSL -o "$dest" "$urls"
}

# ---------- install daemon ----------
install_daemon() {
    local tag="$1" asset="$2"
    mkdir -p "$INSTALL_DIR"
    download_asset "$tag" "$asset" "$INSTALL_DIR/cloud-drive-sync-daemon"
    chmod +x "$INSTALL_DIR/cloud-drive-sync-daemon"
    info "Daemon installed to $INSTALL_DIR/cloud-drive-sync-daemon"
}

# ---------- install UI ----------
install_ui() {
    local tag="$1" distro="$2"

    case "$distro" in
        deb)
            # Global, not local: the EXIT trap runs after this function returns,
            # and under `set -u` a local would be unbound by then.
            UI_TMPDIR=$(mktemp -d)
            trap 'rm -rf "$UI_TMPDIR"' EXIT
            download_asset "$tag" '[^/]+_amd64\.deb' "$UI_TMPDIR/cloud-drive-sync.deb"
            info "Installing .deb package (requires sudo)"
            sudo dpkg -i "$UI_TMPDIR/cloud-drive-sync.deb" || sudo apt-get install -f -y
            ;;
        rpm)
            UI_TMPDIR=$(mktemp -d)
            trap 'rm -rf "$UI_TMPDIR"' EXIT
            download_asset "$tag" '[^/]+\.x86_64\.rpm' "$UI_TMPDIR/cloud-drive-sync.rpm"
            info "Installing .rpm package (requires sudo)"
            sudo rpm -U --force "$UI_TMPDIR/cloud-drive-sync.rpm"
            ;;
        *)
            mkdir -p "$INSTALL_DIR"
            download_asset "$tag" '[^/]+_amd64\.AppImage' "$INSTALL_DIR/cloud-drive-sync-ui.AppImage"
            chmod +x "$INSTALL_DIR/cloud-drive-sync-ui.AppImage"
            info "AppImage installed to $INSTALL_DIR/cloud-drive-sync-ui.AppImage"
            ;;
    esac
}

# ---------- install systemd service ----------
install_service() {
    local tag="$1"
    mkdir -p "$SERVICE_DIR"
    download_asset "$tag" 'cloud-drive-sync-daemon\.service' "$SERVICE_DIR/cloud-drive-sync-daemon.service"
    systemctl --user daemon-reload
    systemctl --user enable cloud-drive-sync-daemon
    info "Systemd user service enabled (start with: systemctl --user start cloud-drive-sync-daemon)"
}

# ---------- ensure ~/.local/bin is on PATH ----------
ensure_path() {
    case ":$PATH:" in
        *":$INSTALL_DIR:"*) ;;
        *)
            warn "$INSTALL_DIR is not on your PATH"
            warn "Add this to your shell profile:  export PATH=\"\$HOME/.local/bin:\$PATH\""
            ;;
    esac
}

# ---------- main ----------
main() {
    info "Cloud Drive Sync installer"

    local daemon_asset
    daemon_asset=$(daemon_asset_name)

    local distro
    distro=$(detect_distro)
    info "Detected package format: $distro"

    local tag
    tag=$(latest_tag || true)
    [ -z "$tag" ] && error "Could not determine latest release"
    info "Latest release: $tag"

    install_daemon "$tag" "$daemon_asset"
    install_ui "$tag" "$distro"
    install_service "$tag"
    ensure_path

    echo
    info "Installation complete!"
    info "Start the daemon:  systemctl --user start cloud-drive-sync-daemon"
    case "$distro" in
        deb|rpm) info "Open the UI:       cloud-drive-sync-ui (or launch from your app menu)" ;;
        # The AppImage adds no command and no menu entry: run the file itself.
        *)       info "Open the UI:       $INSTALL_DIR/cloud-drive-sync-ui.AppImage" ;;
    esac
}

main "$@"
