"""External drive detection and Ubuntu Data Mover backup discovery."""

from __future__ import annotations

import json
import os
import subprocess
from pathlib import Path
from typing import Any, Callable, Optional

from ubuntu_data_mover import BACKUPS_DIR_NAME, MANIFEST_NAME
from ubuntu_data_mover.core.models import BackupManifest, DriveInfo

EXCLUDED_MOUNT_PREFIXES = ("/snap/", "/boot", "/proc", "/sys", "/dev", "/run/snapd")
EXTERNAL_TRANSPORTS = {"usb", "ieee1394", "mmc", "thunderbolt"}
EXTERNAL_MOUNT_PREFIXES = ("/media/", "/run/media/", "/mnt/")


def _get_fs_space(mountpoint: Path) -> tuple[int, int]:
    try:
        st = os.statvfs(mountpoint)
        total = st.f_blocks * st.f_frsize
        free = st.f_bavail * st.f_frsize
        return int(total), int(free)
    except OSError:
        return 0, 0


def scan_drive_for_backups(mountpoint: Path) -> list[BackupManifest]:
    """Scan a mounted directory for valid ubuntu-data-mover-v1 backup folders."""
    found: dict[Path, BackupManifest] = {}
    if not mountpoint.is_dir():
        return []

    candidate_manifests: list[Path] = []

    backups_root = mountpoint / BACKUPS_DIR_NAME
    if backups_root.is_dir():
        try:
            for child in backups_root.iterdir():
                if child.is_dir():
                    mf = child / MANIFEST_NAME
                    if mf.is_file():
                        candidate_manifests.append(mf)
        except OSError:
            pass

    # Fallback: check direct child directories (e.g. if user pointed directly to backups root)
    direct_mf = mountpoint / MANIFEST_NAME
    if direct_mf.is_file():
        candidate_manifests.append(direct_mf)
    try:
        for child in mountpoint.iterdir():
            if child.is_dir() and child.name != BACKUPS_DIR_NAME:
                mf = child / MANIFEST_NAME
                if mf.is_file():
                    candidate_manifests.append(mf)
    except OSError:
        pass

    for mf_path in candidate_manifests:
        try:
            manifest = BackupManifest.load_and_validate(mf_path)
            resolved = mf_path.parent.resolve()
            found[resolved] = manifest
        except Exception:
            # Silently ignore unrelated or incomplete manifest.json files
            continue

    return sorted(found.values(), key=lambda m: m.created_at, reverse=True)


def parse_lsblk_json(
    data: dict[str, Any],
    space_fn: Callable[[Path], tuple[int, int]] = _get_fs_space,
    scan_fn: Callable[[Path], list[BackupManifest]] = scan_drive_for_backups,
) -> list[DriveInfo]:
    """Parse `lsblk -J -b -o NAME,SIZE,FSTYPE,LABEL,MOUNTPOINT,TRAN,RM,HOTPLUG,TYPE` output."""
    drives: list[DriveInfo] = []
    seen_mounts: set[str] = set()

    def walk(node: dict[str, Any], parent_tran: str, parent_rm: bool, parent_hotplug: bool) -> None:
        node_type = str(node.get("type") or "")
        tran = str(node.get("tran") or parent_tran or "").lower()
        rm = bool(node.get("rm")) or parent_rm
        hotplug = bool(node.get("hotplug")) or parent_hotplug

        if node_type == "loop":
            return

        mountpoints: list[str] = []
        mp = node.get("mountpoint")
        if mp:
            mountpoints.append(str(mp))
        mps = node.get("mountpoints")
        if isinstance(mps, list):
            for item in mps:
                if item and str(item) not in mountpoints:
                    mountpoints.append(str(item))

        for mp_str in mountpoints:
            if mp_str == "/" or mp_str.startswith(EXCLUDED_MOUNT_PREFIXES):
                continue
            if mp_str in seen_mounts:
                continue
            is_ext = (
                tran in EXTERNAL_TRANSPORTS
                or rm
                or hotplug
                or mp_str.startswith(EXTERNAL_MOUNT_PREFIXES)
            )
            if not is_ext:
                continue

            seen_mounts.add(mp_str)
            mp_path = Path(mp_str)
            total, free = space_fn(mp_path)
            if total == 0:
                total = int(node.get("size") or 0)
            name = str(node.get("name") or "")
            dev = f"/dev/{name}" if name and not name.startswith("/dev/") else name
            fstype = str(node.get("fstype") or "")
            label = str(node.get("label") or "") or mp_path.name or name
            backups = scan_fn(mp_path)
            drives.append(
                DriveInfo(
                    device=dev,
                    mountpoint=mp_path,
                    label=label,
                    fstype=fstype,
                    total_bytes=total,
                    free_bytes=free,
                    transport=tran or "disk",
                    is_removable=rm or hotplug or tran in EXTERNAL_TRANSPORTS,
                    detected_backups=backups,
                )
            )

        for child in node.get("children") or []:
            if isinstance(child, dict):
                walk(child, tran, rm, hotplug)

    for dev in data.get("blockdevices") or []:
        if isinstance(dev, dict):
            walk(dev, "", False, False)

    return drives


def list_external_drives(include_custom_paths: Optional[list[Path]] = None) -> list[DriveInfo]:
    """Return currently mounted external drives plus any user-selected custom paths."""
    drives: list[DriveInfo] = []
    try:
        proc = subprocess.run(
            [
                "lsblk",
                "-J",
                "-b",
                "-o",
                "NAME,SIZE,FSTYPE,LABEL,MOUNTPOINT,TRAN,RM,HOTPLUG,TYPE",
            ],
            capture_output=True,
            text=True,
            check=True,
        )
        data = json.loads(proc.stdout)
        drives = parse_lsblk_json(data)
    except Exception:
        drives = []

    seen = {str(d.mountpoint.resolve()) for d in drives if d.mountpoint.exists()}
    for custom in include_custom_paths or []:
        if not custom.is_dir():
            continue
        resolved = str(custom.resolve())
        if resolved in seen:
            continue
        seen.add(resolved)
        total, free = _get_fs_space(custom)
        drives.append(
            DriveInfo(
                device="custom",
                mountpoint=custom,
                label=custom.name or str(custom),
                fstype="folder",
                total_bytes=total,
                free_bytes=free,
                transport="custom",
                is_removable=False,
                detected_backups=scan_drive_for_backups(custom),
                is_custom=True,
            )
        )

    return drives


class DriveWatcher:
    """Monitors mount/volume changes via GLib/Gio.VolumeMonitor with debouncing."""

    def __init__(self, on_change: Callable[[], None], debounce_ms: int = 450) -> None:
        self._on_change = on_change
        self._debounce_ms = debounce_ms
        self._timer_id: Optional[int] = None
        self._monitor = None
        self._handler_ids: list[int] = []

    def start(self) -> None:
        try:
            from gi.repository import Gio, GLib  # type: ignore

            self._GLib = GLib
            self._monitor = Gio.VolumeMonitor.get()
            for signal_name in ("mount-added", "mount-removed", "volume-added", "volume-removed"):
                hid = self._monitor.connect(signal_name, self._schedule)
                self._handler_ids.append(hid)
        except Exception:
            self._monitor = None

    def _schedule(self, *_args: Any) -> None:
        if self._timer_id is not None:
            try:
                self._GLib.source_remove(self._timer_id)
            except Exception:
                pass
        self._timer_id = self._GLib.timeout_add(self._debounce_ms, self._fire)

    def _fire(self) -> bool:
        self._timer_id = None
        self._on_change()
        return False

    def stop(self) -> None:
        if self._timer_id is not None:
            try:
                self._GLib.source_remove(self._timer_id)
            except Exception:
                pass
            self._timer_id = None
        if self._monitor is not None:
            for hid in self._handler_ids:
                try:
                    self._monitor.disconnect(hid)
                except Exception:
                    pass
            self._handler_ids.clear()
