# Ubuntu Data Mover

A native **GTK 4 + Libadwaita** desktop app (with a companion CLI) for safely migrating your Ubuntu 24.04 system to a fresh Ubuntu 26.04 installation via an external HDD.

## Key Features

- **Automatic External Drive & Backup Detection**: Monitors connected drives via `Gio.VolumeMonitor` + `lsblk -J`. Recognizes backups created by the tool using an atomic `manifest.json` signature (`magic_id: "ubuntu-data-mover-v1"`) and automatically surfaces a **Restore from This Backup** button.
- **Zero Root-Disk Bloat**: Streams `tar | zstd -T0 -3 [| openssl enc ...]` directly to the external HDD with no large temporary archives on `/` or `/tmp`.
- **Works on Any HDD Filesystem**: Per-category `.tar.zst` archives preserve exact POSIX permissions, symlinks, timestamps, and filenames even on **NTFS / exFAT**.
- **Optional AES-256 Encryption**: Toggleable passphrase encryption (`openssl enc -aes-256-cbc -pbkdf2 -iter 200000 -salt`) with a `passphrase_check.enc` sentinel to verify passphrases before restoring. Passphrases are passed only via the `UDM_PASSPHRASE` env var.
- **Safe Staged Restore**: Verifies SHA-256 checksums before touching target files, creates a pre-restore rollback snapshot (`~/.ubuntu-mover-pre-restore/<timestamp>/`), extracts with `--no-same-owner`, and enforces strict `700`/`600`/`644` permissions on `~/.ssh` and `~/.gnupg`.
- **Least-Privilege Elevation**: The GUI runs unprivileged and invokes an allowlisted helper (`bin/ubuntu-data-mover-privileged`) via `pkexec` only for root-level modules.
- **Self-Carrying HDD Bundle**: Every backup copies the `.deb` installer, `install.sh`, and a standalone runnable copy into `<HDD>/UbuntuDataMover_Tool/` so fresh Ubuntu 26 installs work offline.

## Backup & Restore Modules

| Module | Contents |
|---|---|
| `security` | `~/.ssh`, `~/.gnupg`, `~/.pki`, `~/.gitconfig`, `~/.git-credentials`, `~/.npmrc`, `~/.netrc` |
| `dotfiles_dev` | Shell configs, `.oh-my-zsh`, `.config`, `.local`, IDE/AI configs, themes & icons |
| `home_files` | Remaining user folders (workspaces, `Downloads`, `Documents`, `Pictures`, `Videos`, `snap` user data, etc.) |
| `packages` | Manually installed APT packages, Snap apps (with `--classic` flags), and Flatpak apps |
| `postgresql` | Logical SQL dump via `pg_dumpall` (for clean cross-version upgrades) |
| `docker` | Named Docker volumes data plus container & image inventory |
| `system_gnome` | Safe GNOME `dconf` subtrees, `/etc/hosts`, NetworkManager Wi-Fi profiles, user `crontab`, custom systemd units |

Default exclusions (all toggleable in UI): `~/.cache`, `~/.npm`, `~/.local/share/Trash`, and browser caches. `Downloads`, AI models, and project folders are kept by default, with an optional toggle to skip `node_modules`/`.venv`/`__pycache__`/`target`.

## Build & Install

Requirements (pre-installed on Ubuntu 24.04 / 26.04): `python3`, `python3-gi`, `gir1.2-gtk-4.0`, `gir1.2-adw-1`, `tar`, `zstd`, `openssl`, `pkexec`.

```bash
# Build the .deb package
bash scripts/build_deb.sh

# Install on Ubuntu
sudo apt install ./dist/ubuntu-data-mover_1.0.0_all.deb
```

Launch **Ubuntu Data Mover** from your app menu, or run:

```bash
ubuntu-data-mover
# or CLI:
ubuntu-data-mover-cli scan
ubuntu-data-mover-cli backup --dest /media/$USER/MyHDD
ubuntu-data-mover-cli verify --backup /media/$USER/MyHDD/UbuntuDataMover_Backups/<backup_id>
ubuntu-data-mover-cli restore --backup /media/$USER/MyHDD/UbuntuDataMover_Backups/<backup_id>
```

## Restoring on Fresh Ubuntu 26

1. Plug in your external HDD.
2. Open `<HDD>/UbuntuDataMover_Tool/` in a terminal.
3. Run `bash install.sh` (or `bash run.sh` without installing).
4. Launch **Ubuntu Data Mover** — it automatically detects your backup and shows the **Restore from This Backup** button.

## Running Tests

```bash
PYTHONPATH=src python3 -m unittest discover -s tests -v
```
