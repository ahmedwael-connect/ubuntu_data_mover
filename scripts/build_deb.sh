#!/usr/bin/env bash
set -euo pipefail

ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
VERSION="1.1.1"
PKG="ubuntu-data-mover"
ARCH="all"
STAGE="$(mktemp -d "${TMPDIR:-/tmp}/udm_deb_XXXXXX")"
chmod 0755 "$STAGE"
trap 'rm -rf "$STAGE"' EXIT

mkdir -p "$STAGE/DEBIAN"
mkdir -p "$STAGE/usr/lib/$PKG"
mkdir -p "$STAGE/usr/bin"
mkdir -p "$STAGE/usr/libexec"
mkdir -p "$STAGE/usr/share/applications"
mkdir -p "$STAGE/usr/share/polkit-1/actions"
mkdir -p "$STAGE/usr/share/icons/hicolor/scalable/apps"

# Application code
cp -r "$ROOT/src/ubuntu_data_mover" "$STAGE/usr/lib/$PKG/"
cp -r "$ROOT/scripts" "$STAGE/usr/lib/$PKG/" 2>/dev/null || true
cp -r "$ROOT/data" "$STAGE/usr/lib/$PKG/" 2>/dev/null || true

# Launcher wrappers
cat > "$STAGE/usr/bin/ubuntu-data-mover" << 'EOF'
#!/usr/bin/env bash
set -euo pipefail
export PYTHONPATH="/usr/lib/ubuntu-data-mover${PYTHONPATH:+:$PYTHONPATH}"
exec python3 -m ubuntu_data_mover.ui.app "$@"
EOF
chmod 0755 "$STAGE/usr/bin/ubuntu-data-mover"

cat > "$STAGE/usr/bin/ubuntu-data-mover-cli" << 'EOF'
#!/usr/bin/env bash
set -euo pipefail
export PYTHONPATH="/usr/lib/ubuntu-data-mover${PYTHONPATH:+:$PYTHONPATH}"
exec python3 -m ubuntu_data_mover.cli "$@"
EOF
chmod 0755 "$STAGE/usr/bin/ubuntu-data-mover-cli"

# Privileged helper
cp "$ROOT/bin/ubuntu-data-mover-privileged" "$STAGE/usr/libexec/ubuntu-data-mover-privileged"
chmod 0755 "$STAGE/usr/libexec/ubuntu-data-mover-privileged"

# Desktop entry, PolicyKit action, icon
cp "$ROOT/data/ubuntu-data-mover.desktop" "$STAGE/usr/share/applications/ubuntu-data-mover.desktop"
chmod 0644 "$STAGE/usr/share/applications/ubuntu-data-mover.desktop"

cp "$ROOT/data/com.ubuntudatamover.policy" "$STAGE/usr/share/polkit-1/actions/com.ubuntudatamover.policy"
chmod 0644 "$STAGE/usr/share/polkit-1/actions/com.ubuntudatamover.policy"

cp "$ROOT/data/ubuntu-data-mover.svg" "$STAGE/usr/share/icons/hicolor/scalable/apps/ubuntu-data-mover.svg"
chmod 0644 "$STAGE/usr/share/icons/hicolor/scalable/apps/ubuntu-data-mover.svg"

# Debian control metadata
cat > "$STAGE/DEBIAN/control" << EOF
Package: ${PKG}
Version: ${VERSION}
Section: utils
Priority: optional
Architecture: ${ARCH}
Maintainer: Ubuntu Data Mover <noreply@localhost>
Depends: python3 (>= 3.10), python3-gi, gir1.2-gtk-4.0, gir1.2-adw-1, tar, zstd, openssl, policykit-1 | pkexec
Description: Safe modular Ubuntu 24.04 to 26.04 migration tool
 Native GTK 4 / Libadwaita desktop app and CLI for backing up and restoring
 Ubuntu home data, SSH/GPG keys, dotfiles, installed packages, PostgreSQL
 databases, Docker volumes, and GNOME/system settings across external drives.
EOF

mkdir -p "$ROOT/dist"
OUT_DEB="$ROOT/dist/${PKG}_${VERSION}_${ARCH}.deb"
dpkg-deb --build --root-owner-group "$STAGE" "$OUT_DEB"
echo "Built: $OUT_DEB"
