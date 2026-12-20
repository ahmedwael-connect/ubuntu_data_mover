#!/usr/bin/env bash
set -euo pipefail

DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
DEB_FILE="$(find "$DIR" -maxdepth 2 -name 'ubuntu-data-mover_*.deb' | head -n 1 || true)"

if [[ -n "$DEB_FILE" && -f "$DEB_FILE" ]]; then
  echo "Installing system package: $DEB_FILE"
  if command -v pkexec >/dev/null 2>&1; then
    pkexec apt-get install -y "$DEB_FILE" && {
      echo "Installed! Launch 'Ubuntu Data Mover' from your application menu."
      exit 0
    }
  elif command -v sudo >/dev/null 2>&1; then
    sudo apt-get install -y "$DEB_FILE" && {
      echo "Installed! Launch 'Ubuntu Data Mover' from your application menu."
      exit 0
    }
  fi
  echo "System install skipped/failed; falling back to user-local install."
fi

# Fallback: user-local install into ~/.local/share/ubuntu-data-mover
USER_APP_DIR="$HOME/.local/share/ubuntu-data-mover"
mkdir -p "$USER_APP_DIR" "$HOME/.local/bin" "$HOME/.local/share/applications" "$HOME/.local/share/icons/hicolor/scalable/apps"

rm -rf "$USER_APP_DIR/src" "$USER_APP_DIR/bin" "$USER_APP_DIR/data"
cp -r "$DIR/src" "$USER_APP_DIR/src"
cp -r "$DIR/bin" "$USER_APP_DIR/bin" 2>/dev/null || true
cp -r "$DIR/data" "$USER_APP_DIR/data" 2>/dev/null || true
chmod +x "$USER_APP_DIR/bin/ubuntu-data-mover-privileged" 2>/dev/null || true

cat > "$HOME/.local/bin/ubuntu-data-mover" << EOF
#!/usr/bin/env bash
set -euo pipefail
export PYTHONPATH="$USER_APP_DIR/src\${PYTHONPATH:+:\$PYTHONPATH}"
exec python3 -m ubuntu_data_mover.ui.app "\$@"
EOF
chmod +x "$HOME/.local/bin/ubuntu-data-mover"

if [[ -f "$USER_APP_DIR/data/ubuntu-data-mover.svg" ]]; then
  cp "$USER_APP_DIR/data/ubuntu-data-mover.svg" "$HOME/.local/share/icons/hicolor/scalable/apps/ubuntu-data-mover.svg"
fi

cat > "$HOME/.local/share/applications/ubuntu-data-mover.desktop" << EOF
[Desktop Entry]
Type=Application
Name=Ubuntu Data Mover
Comment=Safely back up and restore Ubuntu data, SSH keys, configs, packages, and databases
Exec=$HOME/.local/bin/ubuntu-data-mover
Icon=ubuntu-data-mover
Terminal=false
Categories=System;Utility;Archiving;
StartupNotify=true
EOF

echo "Installed to user directory! Run ~/.local/bin/ubuntu-data-mover or open 'Ubuntu Data Mover' from your app menu."
