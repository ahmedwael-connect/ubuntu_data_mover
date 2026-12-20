"""Core data models for Ubuntu Data Mover."""

from __future__ import annotations

import json
import os
import platform
from dataclasses import asdict, dataclass, field
from datetime import datetime, timezone
from enum import Enum
from pathlib import Path
from typing import Any, Optional

from ubuntu_data_mover import MAGIC_ID, SCHEMA_VERSION


class BackupModuleId(str, Enum):
    SECURITY = "security"
    DOTFILES_DEV = "dotfiles_dev"
    HOME_FILES = "home_files"
    PACKAGES = "packages"
    POSTGRESQL = "postgresql"
    DOCKER = "docker"
    SYSTEM_GNOME = "system_gnome"


RESTORE_ORDER: list[BackupModuleId] = [
    BackupModuleId.PACKAGES,
    BackupModuleId.SECURITY,
    BackupModuleId.DOTFILES_DEV,
    BackupModuleId.HOME_FILES,
    BackupModuleId.SYSTEM_GNOME,
    BackupModuleId.POSTGRESQL,
    BackupModuleId.DOCKER,
]


@dataclass(frozen=True)
class ModuleMeta:
    id: BackupModuleId
    title: str
    description: str
    requires_root_backup: bool = False
    requires_root_restore: bool = False
    default_enabled: bool = True


MODULE_META: dict[BackupModuleId, ModuleMeta] = {
    BackupModuleId.SECURITY: ModuleMeta(
        id=BackupModuleId.SECURITY,
        title="Security & Identity",
        description="SSH keys, GPG keys, PKI certs, Git config & credentials, .npmrc, .netrc",
        default_enabled=True,
    ),
    BackupModuleId.DOTFILES_DEV: ModuleMeta(
        id=BackupModuleId.DOTFILES_DEV,
        title="Shell, Dotfiles & AI/IDE Configs",
        description=".bashrc, .zshrc, Oh My Zsh, .config, .local, VS Code, Cursor, AI tools, themes",
        default_enabled=True,
    ),
    BackupModuleId.HOME_FILES: ModuleMeta(
        id=BackupModuleId.HOME_FILES,
        title="Personal & Workspace Files",
        description="Projects, workspaces, Odoo, Downloads, Documents, Pictures, Videos, Snap data",
        default_enabled=True,
    ),
    BackupModuleId.PACKAGES: ModuleMeta(
        id=BackupModuleId.PACKAGES,
        title="Installed Packages List",
        description="APT manual packages, Snap apps (classic flags), and Flatpak apps",
        requires_root_restore=True,
        default_enabled=True,
    ),
    BackupModuleId.POSTGRESQL: ModuleMeta(
        id=BackupModuleId.POSTGRESQL,
        title="PostgreSQL Databases",
        description="Logical SQL dump (pg_dumpall) for clean Ubuntu 24 → 26 version upgrades",
        requires_root_backup=True,
        requires_root_restore=True,
        default_enabled=True,
    ),
    BackupModuleId.DOCKER: ModuleMeta(
        id=BackupModuleId.DOCKER,
        title="Docker Volumes & Inventory",
        description="Named Docker volumes data plus container & image inventory",
        requires_root_backup=True,
        requires_root_restore=True,
        default_enabled=True,
    ),
    BackupModuleId.SYSTEM_GNOME: ModuleMeta(
        id=BackupModuleId.SYSTEM_GNOME,
        title="GNOME & System Settings",
        description="Safe dconf settings, /etc/hosts, Wi-Fi profiles, crontab, custom systemd units, /usr/local/bin CLI tools",
        requires_root_backup=True,
        requires_root_restore=True,
        default_enabled=True,
    ),
}


@dataclass
class ModuleRecord:
    id: str
    filename: str
    encrypted: bool
    size_bytes: int
    sha256: str
    item_count: int = 0
    notes: str = ""
    extra: dict[str, Any] = field(default_factory=dict)

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> "ModuleRecord":
        return cls(
            id=str(data["id"]),
            filename=str(data["filename"]),
            encrypted=bool(data.get("encrypted", False)),
            size_bytes=int(data.get("size_bytes", 0)),
            sha256=str(data.get("sha256", "")),
            item_count=int(data.get("item_count", 0)),
            notes=str(data.get("notes", "")),
            extra=dict(data.get("extra", {})),
        )


@dataclass
class BackupManifest:
    backup_id: str
    created_at: str
    source_os: str
    source_hostname: str
    source_username: str
    source_uid: int
    encrypted: bool
    exclusions: dict[str, Any]
    modules: list[ModuleRecord]
    source_shell: str = ""
    magic_id: str = MAGIC_ID
    schema_version: int = SCHEMA_VERSION
    backup_dir: Optional[Path] = field(default=None, repr=False)

    @property
    def total_size_bytes(self) -> int:
        return sum(m.size_bytes for m in self.modules)

    def module_map(self) -> dict[str, ModuleRecord]:
        return {m.id: m for m in self.modules}

    def to_dict(self) -> dict[str, Any]:
        return {
            "magic_id": self.magic_id,
            "schema_version": self.schema_version,
            "backup_id": self.backup_id,
            "created_at": self.created_at,
            "source_os": self.source_os,
            "source_hostname": self.source_hostname,
            "source_username": self.source_username,
            "source_uid": self.source_uid,
            "source_shell": self.source_shell,
            "encrypted": self.encrypted,
            "exclusions": self.exclusions,
            "modules": [asdict(m) for m in self.modules],
        }

    def save_atomic(self, path: Path) -> None:
        """Write manifest.json atomically so incomplete backups are never valid."""
        path.parent.mkdir(parents=True, exist_ok=True)
        tmp_path = path.with_suffix(".json.tmp")
        payload = json.dumps(self.to_dict(), indent=2, sort_keys=False) + "\n"
        tmp_path.write_text(payload, encoding="utf-8")
        os.replace(tmp_path, path)

    @classmethod
    def load_and_validate(cls, path: Path) -> "BackupManifest":
        raw = json.loads(path.read_text(encoding="utf-8"))
        if not isinstance(raw, dict):
            raise ValueError("Manifest root must be a JSON object")
        if raw.get("magic_id") != MAGIC_ID:
            raise ValueError(f"Unrecognized magic_id: {raw.get('magic_id')!r}")
        if int(raw.get("schema_version", -1)) != SCHEMA_VERSION:
            raise ValueError(f"Unsupported schema_version: {raw.get('schema_version')!r}")
        modules = [ModuleRecord.from_dict(m) for m in raw.get("modules", [])]
        return cls(
            magic_id=raw["magic_id"],
            schema_version=int(raw["schema_version"]),
            backup_id=str(raw["backup_id"]),
            created_at=str(raw["created_at"]),
            source_os=str(raw.get("source_os", "Ubuntu")),
            source_hostname=str(raw.get("source_hostname", "")),
            source_username=str(raw.get("source_username", "")),
            source_uid=int(raw.get("source_uid", 1000)),
            source_shell=str(raw.get("source_shell", "")),
            encrypted=bool(raw.get("encrypted", False)),
            exclusions=dict(raw.get("exclusions", {})),
            modules=modules,
            backup_dir=path.parent,
        )


@dataclass
class DriveInfo:
    device: str
    mountpoint: Path
    label: str
    fstype: str
    total_bytes: int
    free_bytes: int
    transport: str
    is_removable: bool
    detected_backups: list[BackupManifest] = field(default_factory=list)
    is_custom: bool = False

    @property
    def display_name(self) -> str:
        name = self.label or self.mountpoint.name or self.device
        return f"{name} ({self.fstype.upper() if self.fstype else 'DISK'})"


@dataclass
class BackupOptions:
    dest_mountpoint: Path
    modules: list[BackupModuleId]
    exclude_caches: bool = True
    exclude_dev_artifacts: bool = False
    custom_excludes: list[str] = field(default_factory=list)
    encrypt: bool = False
    passphrase: str = ""
    copy_tool_bundle: bool = True
    verify_after_backup: bool = True
    source_home: Optional[Path] = None
    skip_privileged: bool = False


@dataclass
class RestoreOptions:
    backup_dir: Path
    modules: list[BackupModuleId]
    target_home: Optional[Path] = None
    passphrase: str = ""
    verify_checksums: bool = True
    create_rollback_snapshot: bool = True
    skip_privileged: bool = False


@dataclass
class OperationResult:
    success: bool
    cancelled: bool = False
    message: str = ""
    backup_dir: Optional[Path] = None
    rollback_dir: Optional[Path] = None
    report_path: Optional[Path] = None
    warnings: list[str] = field(default_factory=list)
    errors: list[str] = field(default_factory=list)


def detect_os_pretty_name() -> str:
    os_release = Path("/etc/os-release")
    if os_release.is_file():
        for line in os_release.read_text(encoding="utf-8", errors="ignore").splitlines():
            if line.startswith("PRETTY_NAME="):
                return line.split("=", 1)[1].strip().strip('"')
    return f"{platform.system()} {platform.release()}"


def format_bytes(num_bytes: int) -> str:
    if num_bytes < 0:
        return "0 B"
    units = ["B", "KB", "MB", "GB", "TB"]
    value = float(num_bytes)
    for unit in units:
        if value < 1024.0 or unit == units[-1]:
            return f"{value:.1f} {unit}" if unit != "B" else f"{int(value)} B"
        value /= 1024.0
    return f"{value:.1f} TB"


def utc_now_iso() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")
