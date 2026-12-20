"""Modular backup and restore handlers for Ubuntu Data Mover."""

from __future__ import annotations

import json
import os
import shutil
import subprocess
import tempfile
import threading
from pathlib import Path
from typing import Callable, Optional

from ubuntu_data_mover.core.crypto import stream_from_archive, stream_to_archive
from ubuntu_data_mover.core.models import (
    BackupModuleId,
    BackupOptions,
    ModuleRecord,
)
from ubuntu_data_mover.core.privileged import build_privileged_cmd, run_privileged_json

SECURITY_NAMES: tuple[str, ...] = (
    ".ssh",
    ".gnupg",
    ".pki",
    ".gitconfig",
    ".git-credentials",
    ".npmrc",
    ".netrc",
)

# Dotfiles/folders categorized under dotfiles_dev (any other top-level dotfile also goes here)
DEFAULT_CACHE_EXCLUDES: tuple[str, ...] = (
    ".cache",
    ".npm",
    ".local/share/Trash",
    "Cache",
    "Code Cache",
    "GPUCache",
    "CachedData",
    "Service Worker/CacheStorage",
)

DEV_ARTIFACT_EXCLUDES: tuple[str, ...] = (
    "node_modules",
    ".venv",
    "venv",
    "__pycache__",
    "target",
)

SAFE_DCONF_PATHS: tuple[str, ...] = (
    "/org/gnome/desktop/",
    "/org/gnome/settings-daemon/plugins/media-keys/",
    "/org/gnome/terminal/",
    "/org/gnome/shell/extensions/",
)

# Never back up our own rollback snapshots or reports by default
INTERNAL_EXCLUDES: tuple[str, ...] = (
    ".ubuntu-mover-pre-restore",
    ".ubuntu-mover-reports",
)

LogFn = Callable[[str], None]
ProgressBytesFn = Callable[[int], None]


def build_tar_exclude_args(options: BackupOptions) -> list[str]:
    args: list[str] = []
    for item in INTERNAL_EXCLUDES:
        args.extend(["--exclude", item, "--exclude", f"./{item}"])
    if options.exclude_caches:
        args.extend([
            "--exclude=.cache",
            "--exclude=./.cache",
            "--exclude=.npm",
            "--exclude=./.npm",
            "--exclude=.local/share/Trash",
            "--exclude=./.local/share/Trash",
            "--exclude=Cache",
            "--exclude=Code Cache",
            "--exclude=GPUCache",
            "--exclude=CachedData",
            "--exclude=Service Worker/CacheStorage",
        ])
    if options.exclude_dev_artifacts:
        for pat in DEV_ARTIFACT_EXCLUDES:
            args.append(f"--exclude={pat}")
    return args


def classify_home_entries(
    home_dir: Path,
    exclude_caches: bool = True,
    custom_excludes: Optional[list[str]] = None,
) -> dict[BackupModuleId, list[str]]:
    """Partition top-level entries of `home_dir` cleanly with zero duplication."""
    security: list[str] = []
    dotfiles_dev: list[str] = []
    home_files: list[str] = []

    if not home_dir.is_dir():
        return {
            BackupModuleId.SECURITY: security,
            BackupModuleId.DOTFILES_DEV: dotfiles_dev,
            BackupModuleId.HOME_FILES: home_files,
        }

    sec_set = set(SECURITY_NAMES)
    internal_set = set(INTERNAL_EXCLUDES)
    cache_top_set = {".cache", ".npm"} if exclude_caches else set()
    custom_set = set(custom_excludes or [])

    for entry in sorted(home_dir.iterdir(), key=lambda p: p.name.lower()):
        name = entry.name
        if name in internal_set or name in cache_top_set or name in custom_set:
            continue
        if name in sec_set:
            security.append(name)
        elif name.startswith("."):
            dotfiles_dev.append(name)
        else:
            home_files.append(name)

    return {
        BackupModuleId.SECURITY: security,
        BackupModuleId.DOTFILES_DEV: dotfiles_dev,
        BackupModuleId.HOME_FILES: home_files,
    }


def _dir_size_bounded(path: Path, max_entries: int = 25000) -> int:
    """Fast bounded size estimate so the UI stays snappy on huge dev dirs."""
    if path.is_symlink():
        return 0
    if path.is_file():
        try:
            return path.stat().st_size
        except OSError:
            return 0
    total = 0
    seen = 0
    for root, dirs, files in os.walk(path, followlinks=False):
        # Skip heavy caches during quick estimate
        dirs[:] = [d for d in dirs if d not in (".cache", "Trash")]
        for fname in files:
            seen += 1
            if seen > max_entries:
                return total
            try:
                total += os.lstat(os.path.join(root, fname)).st_size
            except OSError:
                continue
    return total


def estimate_module_sizes(
    home_dir: Path,
    exclude_caches: bool = True,
    custom_excludes: Optional[list[str]] = None,
) -> dict[BackupModuleId, int]:
    classified = classify_home_entries(
        home_dir,
        exclude_caches=exclude_caches,
        custom_excludes=custom_excludes,
    )
    estimates: dict[BackupModuleId, int] = {}
    for mod in (BackupModuleId.SECURITY, BackupModuleId.DOTFILES_DEV, BackupModuleId.HOME_FILES):
        estimates[mod] = sum(_dir_size_bounded(home_dir / name) for name in classified[mod])
    estimates[BackupModuleId.PACKAGES] = 0
    estimates[BackupModuleId.POSTGRESQL] = 0
    estimates[BackupModuleId.DOCKER] = 0
    estimates[BackupModuleId.SYSTEM_GNOME] = 0
    return estimates


def _archive_filename(mod_id: BackupModuleId, encrypted: bool) -> str:
    suffix = ".tar.zst.enc" if encrypted else ".tar.zst"
    return f"{mod_id.value}{suffix}"


def _sql_archive_filename(mod_id: BackupModuleId, encrypted: bool) -> str:
    suffix = ".sql.zst.enc" if encrypted else ".sql.zst"
    return f"{mod_id.value}{suffix}"


def snapshot_existing_targets(
    target_home: Path,
    relative_names: list[str],
    rollback_root: Path,
    log: LogFn,
    max_dir_bytes: Optional[int] = None,
) -> int:
    """Copy existing files/directories into rollback_root before overwriting.

    If `max_dir_bytes` is provided, directories exceeding it are skipped with a
    warning so rollback snapshots cannot exhaust root disk space.
    """
    snapshotted = 0
    for rel in relative_names:
        src = target_home / rel
        if not src.exists() and not src.is_symlink():
            continue
        if max_dir_bytes is not None and src.is_dir() and not src.is_symlink():
            est = _dir_size_bounded(src, max_entries=50000)
            if est > max_dir_bytes:
                log(
                    f"Skipping rollback snapshot of large folder '{rel}' "
                    f"(>{max_dir_bytes // (1024 * 1024)} MB cap) to protect disk space."
                )
                continue
        dst = rollback_root / rel
        dst.parent.mkdir(parents=True, exist_ok=True)
        try:
            if src.is_symlink():
                if dst.exists() or dst.is_symlink():
                    dst.unlink()
                os.symlink(os.readlink(src), dst)
            elif src.is_dir():
                shutil.copytree(src, dst, symlinks=True, dirs_exist_ok=True)
            else:
                shutil.copy2(src, dst)
            snapshotted += 1
        except OSError as exc:
            log(f"Warning: could not snapshot {rel}: {exc}")
    return snapshotted


def enforce_security_permissions(target_home: Path, log: LogFn) -> None:
    """Enforce strict POSIX permissions on ~/.ssh, ~/.gnupg, and credential files."""
    ssh_dir = target_home / ".ssh"
    if ssh_dir.is_dir():
        try:
            os.chmod(ssh_dir, 0o700)
        except OSError:
            pass
        for item in ssh_dir.iterdir():
            if not item.is_file() or item.is_symlink():
                continue
            try:
                name = item.name
                if name.endswith(".pub") or name in ("known_hosts", "known_hosts.old"):
                    os.chmod(item, 0o644)
                else:
                    # Private keys, config, authorized_keys, etc.
                    os.chmod(item, 0o600)
            except OSError as exc:
                log(f"Warning: chmod failed on .ssh/{item.name}: {exc}")
        log("Enforced strict permissions on ~/.ssh (700/600/644)")

    gnupg_dir = target_home / ".gnupg"
    if gnupg_dir.is_dir():
        try:
            os.chmod(gnupg_dir, 0o700)
            for root, dirs, files in os.walk(gnupg_dir, followlinks=False):
                for d in dirs:
                    os.chmod(os.path.join(root, d), 0o700)
                for f in files:
                    p = os.path.join(root, f)
                    if not os.path.islink(p):
                        os.chmod(p, 0o600)
        except OSError as exc:
            log(f"Warning: chmod failed on ~/.gnupg: {exc}")
        log("Enforced strict permissions on ~/.gnupg (700/600)")

    for rel in (".git-credentials", ".netrc", ".npmrc"):
        p = target_home / rel
        if p.is_file() and not p.is_symlink():
            try:
                os.chmod(p, 0o600)
            except OSError:
                pass


def _backup_home_subset(
    mod_id: BackupModuleId,
    home_dir: Path,
    entries: list[str],
    modules_dir: Path,
    options: BackupOptions,
    cancel_event: threading.Event,
    log: LogFn,
    progress_cb: Optional[ProgressBytesFn],
) -> ModuleRecord:
    filename = _archive_filename(mod_id, options.encrypt)
    dest = modules_dir / filename
    passphrase = options.passphrase if options.encrypt else None

    if not entries:
        # Empty archive so restore remains consistent
        cmd = ["tar", "-cf", "-", "-T", "/dev/null"]
        size, digest = stream_to_archive(cmd, dest, passphrase, cancel_event, progress_cb)
        return ModuleRecord(
            id=mod_id.value,
            filename=f"modules/{filename}",
            encrypted=options.encrypt,
            size_bytes=size,
            sha256=digest,
            item_count=0,
            notes="No matching entries found",
            extra={"entries": []},
        )

    exclude_args = build_tar_exclude_args(options) if mod_id != BackupModuleId.SECURITY else []
    cmd = [
        "tar",
        "-C",
        str(home_dir),
        "--warning=no-file-changed",
        "--ignore-failed-read",
        *exclude_args,
        "-cf",
        "-",
        "--",
        *entries,
    ]
    log(f"Archiving {len(entries)} top-level item(s) for {mod_id.value}...")
    size, digest = stream_to_archive(
        cmd,
        dest,
        passphrase=passphrase,
        cancel_event=cancel_event,
        progress_cb=progress_cb,
        acceptable_producer_codes=(0, 1),
    )
    return ModuleRecord(
        id=mod_id.value,
        filename=f"modules/{filename}",
        encrypted=options.encrypt,
        size_bytes=size,
        sha256=digest,
        item_count=len(entries),
        extra={"entries": entries},
    )


def _restore_home_subset(
    record: ModuleRecord,
    backup_dir: Path,
    target_home: Path,
    passphrase: Optional[str],
    rollback_dir: Optional[Path],
    cancel_event: threading.Event,
    log: LogFn,
    progress_cb: Optional[ProgressBytesFn],
) -> None:
    src = backup_dir / record.filename
    entries = record.extra.get("entries") or []
    if rollback_dir is not None and entries:
        max_dir_bytes: Optional[int] = None
        if record.id == BackupModuleId.HOME_FILES.value:
            try:
                st = os.statvfs(rollback_dir)
                free_bytes = st.f_bavail * st.f_frsize
                # Cap per-directory rollback copy at min(1 GB, 25% of free space)
                max_dir_bytes = min(1024 * 1024 * 1024, max(free_bytes // 4, 0))
            except OSError:
                max_dir_bytes = 512 * 1024 * 1024
        count = snapshot_existing_targets(
            target_home,
            entries,
            rollback_dir,
            log,
            max_dir_bytes=max_dir_bytes,
        )
        if count:
            log(f"Snapshotted {count} existing item(s) to rollback folder before restoring {record.id}")

    target_home.mkdir(parents=True, exist_ok=True)
    consumer = ["tar", "-C", str(target_home), "--no-same-owner", "--no-overwrite-dir", "-xf", "-"]
    stderr = stream_from_archive(
        src,
        consumer,
        passphrase=passphrase if record.encrypted else None,
        cancel_event=cancel_event,
        progress_cb=progress_cb,
    )
    if stderr:
        log(f"tar notes ({record.id}): {stderr}")

    if record.id == BackupModuleId.SECURITY.value:
        enforce_security_permissions(target_home, log)


def _collect_packages_data() -> dict:
    apt_manual: list[str] = []
    if shutil.which("apt-mark"):
        p = subprocess.run(["apt-mark", "showmanual"], capture_output=True, text=True, check=False)
        if p.returncode == 0:
            apt_manual = [line.strip() for line in p.stdout.splitlines() if line.strip()]

    snaps: list[dict] = []
    if shutil.which("snap"):
        p = subprocess.run(["snap", "list"], capture_output=True, text=True, check=False)
        if p.returncode == 0:
            lines = p.stdout.splitlines()
            for line in lines[1:]:
                parts = line.split()
                if not parts:
                    continue
                name = parts[0]
                notes = parts[-1] if len(parts) >= 6 else ""
                classic = "classic" in notes.split(",")
                # Skip base/runtime snaps that snapd manages automatically
                if name.startswith(("core", "bare", "gnome-", "gtk-common-themes", "kf6-", "mesa-", "snapd")):
                    continue
                snaps.append({"name": name, "classic": classic})

    flatpaks: list[dict] = []
    if shutil.which("flatpak"):
        p = subprocess.run(
            ["flatpak", "list", "--app", "--columns=application,origin"],
            capture_output=True,
            text=True,
            check=False,
        )
        if p.returncode == 0:
            for line in p.stdout.splitlines():
                parts = line.strip().split("\t")
                if parts and parts[0]:
                    flatpaks.append({
                        "app_id": parts[0].strip(),
                        "origin": parts[1].strip() if len(parts) > 1 else "flathub",
                    })

    return {
        "apt_manual": sorted(set(apt_manual)),
        "snaps": snaps,
        "flatpaks": flatpaks,
    }


def backup_packages(
    modules_dir: Path,
    options: BackupOptions,
    cancel_event: threading.Event,
    log: LogFn,
    progress_cb: Optional[ProgressBytesFn],
) -> ModuleRecord:
    data = _collect_packages_data()
    filename = _archive_filename(BackupModuleId.PACKAGES, options.encrypt)
    dest = modules_dir / filename
    passphrase = options.passphrase if options.encrypt else None

    with tempfile.TemporaryDirectory(prefix="udm_pkg_") as td:
        pkg_json = Path(td) / "packages.json"
        pkg_json.write_text(json.dumps(data, indent=2), encoding="utf-8")
        cmd = ["tar", "-C", td, "-cf", "-", "packages.json"]
        size, digest = stream_to_archive(cmd, dest, passphrase, cancel_event, progress_cb)

    total_items = len(data["apt_manual"]) + len(data["snaps"]) + len(data["flatpaks"])
    notes = f"{len(data['apt_manual'])} APT, {len(data['snaps'])} Snap, {len(data['flatpaks'])} Flatpak"
    log(f"Saved package manifest: {notes}")
    return ModuleRecord(
        id=BackupModuleId.PACKAGES.value,
        filename=f"modules/{filename}",
        encrypted=options.encrypt,
        size_bytes=size,
        sha256=digest,
        item_count=total_items,
        notes=notes,
    )


def restore_packages(
    record: ModuleRecord,
    backup_dir: Path,
    passphrase: Optional[str],
    skip_privileged: bool,
    report_lines: list[str],
    cancel_event: threading.Event,
    log: LogFn,
) -> None:
    src = backup_dir / record.filename
    with tempfile.TemporaryDirectory(prefix="udm_rpkg_") as td:
        stream_from_archive(
            src,
            ["tar", "-C", td, "-xf", "-"],
            passphrase=passphrase if record.encrypted else None,
            cancel_event=cancel_event,
        )
        pkg_file = Path(td) / "packages.json"
        if not pkg_file.is_file():
            log("Warning: packages.json missing from archive")
            return
        data = json.loads(pkg_file.read_text(encoding="utf-8"))

        apt_pkgs = data.get("apt_manual") or []
        snaps = data.get("snaps") or []
        flatpaks = data.get("flatpaks") or []

        report_lines.append("=== Packages Restore Report ===")

        if skip_privileged:
            log("Skipping privileged APT/Snap reinstall (skip_privileged enabled); listing in report.")
            report_lines.append(f"APT packages saved ({len(apt_pkgs)}): skipped (unprivileged mode)")
            report_lines.append(f"Snap packages saved ({len(snaps)}): skipped (unprivileged mode)")
        else:
            if apt_pkgs:
                apt_list_path = Path(td) / "apt_packages.txt"
                apt_list_path.write_text("\n".join(apt_pkgs) + "\n", encoding="utf-8")
                log(f"Reinstalling {len(apt_pkgs)} APT packages (best-effort)...")
                try:
                    rc, out, err = run_privileged_json("install-apt-packages", ["--list-file", str(apt_list_path)])
                    if rc == 0 and out:
                        res = json.loads(out)
                        inst = res.get("installed", [])
                        skip = res.get("skipped", [])
                        report_lines.append(f"APT installed ({len(inst)}), skipped/unavailable ({len(skip)})")
                        if skip:
                            report_lines.append("APT skipped: " + ", ".join(skip))
                        log(f"APT complete: {len(inst)} installed, {len(skip)} skipped")
                    else:
                        report_lines.append(f"APT reinstall failed: {err}")
                        log(f"Warning: APT reinstall returned {rc}: {err}")
                except Exception as exc:
                    report_lines.append(f"APT reinstall error: {exc}")
                    log(f"Warning: APT reinstall error: {exc}")

            if snaps:
                snap_list_path = Path(td) / "snap_packages.json"
                snap_list_path.write_text(json.dumps(snaps), encoding="utf-8")
                log(f"Reinstalling {len(snaps)} Snap packages (best-effort)...")
                try:
                    rc, out, err = run_privileged_json("install-snaps", ["--list-file", str(snap_list_path)])
                    if rc == 0 and out:
                        res = json.loads(out)
                        inst = res.get("installed", [])
                        skip = res.get("skipped", [])
                        report_lines.append(f"Snap installed ({len(inst)}), skipped ({len(skip)})")
                        if skip:
                            report_lines.append("Snap skipped: " + ", ".join(skip))
                        log(f"Snap complete: {len(inst)} installed, {len(skip)} skipped")
                    else:
                        report_lines.append(f"Snap reinstall failed: {err}")
                except Exception as exc:
                    report_lines.append(f"Snap reinstall error: {exc}")

        if flatpaks and shutil.which("flatpak"):
            fp_inst = []
            fp_skip = []
            for fp in flatpaks:
                app_id = fp.get("app_id", "")
                origin = fp.get("origin", "flathub")
                if not app_id:
                    continue
                p = subprocess.run(
                    ["flatpak", "install", "-y", "--noninteractive", origin, app_id],
                    capture_output=True,
                    text=True,
                    check=False,
                )
                if p.returncode == 0:
                    fp_inst.append(app_id)
                else:
                    fp_skip.append(app_id)
            report_lines.append(f"Flatpak installed ({len(fp_inst)}), skipped ({len(fp_skip)})")
            if fp_skip:
                report_lines.append("Flatpak skipped: " + ", ".join(fp_skip))
        elif flatpaks:
            report_lines.append(f"Flatpak not installed; {len(flatpaks)} app(s) logged for manual install.")


def backup_postgresql(
    modules_dir: Path,
    options: BackupOptions,
    cancel_event: threading.Event,
    log: LogFn,
    progress_cb: Optional[ProgressBytesFn],
) -> Optional[ModuleRecord]:
    if options.skip_privileged:
        log("Skipping PostgreSQL backup (skip_privileged enabled)")
        return None
    if not shutil.which("pg_dumpall"):
        log("PostgreSQL (pg_dumpall) not found; skipping.")
        return None

    filename = _sql_archive_filename(BackupModuleId.POSTGRESQL, options.encrypt)
    dest = modules_dir / filename
    passphrase = options.passphrase if options.encrypt else None
    cmd = build_privileged_cmd("dump-postgres")
    log("Dumping PostgreSQL cluster via pg_dumpall (pkexec)...")
    size, digest = stream_to_archive(cmd, dest, passphrase, cancel_event, progress_cb)
    return ModuleRecord(
        id=BackupModuleId.POSTGRESQL.value,
        filename=f"modules/{filename}",
        encrypted=options.encrypt,
        size_bytes=size,
        sha256=digest,
        item_count=1,
        notes="Logical SQL dump via pg_dumpall",
    )


def restore_postgresql(
    record: ModuleRecord,
    backup_dir: Path,
    passphrase: Optional[str],
    skip_privileged: bool,
    cancel_event: threading.Event,
    log: LogFn,
    progress_cb: Optional[ProgressBytesFn],
) -> None:
    if skip_privileged:
        log("Skipping PostgreSQL restore (skip_privileged enabled)")
        return
    if not shutil.which("psql"):
        log("Warning: psql is not installed on target system; skipping PostgreSQL import.")
        return
    src = backup_dir / record.filename
    cmd = build_privileged_cmd("restore-postgres")
    log("Importing PostgreSQL logical dump via psql (pkexec)...")
    stream_from_archive(
        src,
        cmd,
        passphrase=passphrase if record.encrypted else None,
        cancel_event=cancel_event,
        progress_cb=progress_cb,
    )
    log("PostgreSQL restore finished.")


def backup_docker(
    modules_dir: Path,
    options: BackupOptions,
    cancel_event: threading.Event,
    log: LogFn,
    progress_cb: Optional[ProgressBytesFn],
) -> Optional[ModuleRecord]:
    if not shutil.which("docker"):
        log("Docker CLI not found; skipping Docker module.")
        return None

    volumes: list[str] = []
    p_vol = subprocess.run(["docker", "volume", "ls", "-q"], capture_output=True, text=True, check=False)
    if p_vol.returncode == 0:
        volumes = [v.strip() for v in p_vol.stdout.splitlines() if v.strip()]

    containers = subprocess.run(["docker", "ps", "-a", "--format", "{{json .}}"], capture_output=True, text=True, check=False)
    images = subprocess.run(["docker", "images", "--format", "{{json .}}"], capture_output=True, text=True, check=False)

    inventory = {
        "volumes": volumes,
        "containers": [json.loads(line) for line in containers.stdout.splitlines() if line.strip()] if containers.returncode == 0 else [],
        "images": [json.loads(line) for line in images.stdout.splitlines() if line.strip()] if images.returncode == 0 else [],
    }
    inv_path = modules_dir / "docker_inventory.json"
    inv_path.write_text(json.dumps(inventory, indent=2), encoding="utf-8")

    if options.skip_privileged or not volumes:
        msg = "Docker inventory saved" + (" (no named volumes)" if not volumes else " (volumes skipped)")
        log(msg)
        return ModuleRecord(
            id=BackupModuleId.DOCKER.value,
            filename="modules/docker_inventory.json",
            encrypted=False,
            size_bytes=inv_path.stat().st_size,
            sha256="",  # engine computes if needed
            item_count=len(volumes),
            notes=msg,
            extra={"volumes": volumes, "volumes_archived": False},
        )

    filename = _archive_filename(BackupModuleId.DOCKER, options.encrypt)
    dest = modules_dir / filename
    passphrase = options.passphrase if options.encrypt else None
    cmd = build_privileged_cmd("backup-docker-volumes", ["--volumes", ",".join(volumes)])
    log(f"Archiving {len(volumes)} Docker volume(s) (pkexec)...")
    size, digest = stream_to_archive(cmd, dest, passphrase, cancel_event, progress_cb)
    return ModuleRecord(
        id=BackupModuleId.DOCKER.value,
        filename=f"modules/{filename}",
        encrypted=options.encrypt,
        size_bytes=size,
        sha256=digest,
        item_count=len(volumes),
        notes=f"{len(volumes)} volume(s) + inventory JSON",
        extra={"volumes": volumes, "volumes_archived": True},
    )


def restore_docker(
    record: ModuleRecord,
    backup_dir: Path,
    passphrase: Optional[str],
    skip_privileged: bool,
    cancel_event: threading.Event,
    log: LogFn,
    progress_cb: Optional[ProgressBytesFn],
) -> None:
    if skip_privileged or not record.extra.get("volumes_archived"):
        log("Docker volume archive not restored (skipped or inventory-only).")
        return
    if not shutil.which("docker"):
        log("Warning: Docker not installed on target system; skipping volume restore.")
        return
    volumes = record.extra.get("volumes") or []
    src = backup_dir / record.filename
    cmd = build_privileged_cmd("restore-docker-volumes", ["--volumes", ",".join(volumes)])
    log(f"Restoring {len(volumes)} Docker volume(s) (pkexec)...")
    stream_from_archive(
        src,
        cmd,
        passphrase=passphrase if record.encrypted else None,
        cancel_event=cancel_event,
        progress_cb=progress_cb,
    )
    log("Docker volume restore finished.")


def backup_system_gnome(
    modules_dir: Path,
    options: BackupOptions,
    cancel_event: threading.Event,
    log: LogFn,
    progress_cb: Optional[ProgressBytesFn],
) -> ModuleRecord:
    filename = _archive_filename(BackupModuleId.SYSTEM_GNOME, options.encrypt)
    dest = modules_dir / filename
    passphrase = options.passphrase if options.encrypt else None

    with tempfile.TemporaryDirectory(prefix="udm_sys_") as td:
        tdir = Path(td)
        if shutil.which("dconf"):
            safe_dir = tdir / "dconf_safe"
            safe_dir.mkdir()
            for idx, dpath in enumerate(SAFE_DCONF_PATHS):
                p = subprocess.run(["dconf", "dump", dpath], capture_output=True, text=True, check=False)
                if p.returncode == 0 and p.stdout.strip():
                    safe_name = dpath.strip("/").replace("/", "_")
                    (safe_dir / f"{idx}_{safe_name}.ini").write_text(p.stdout, encoding="utf-8")

            p_full = subprocess.run(["dconf", "dump", "/"], capture_output=True, text=True, check=False)
            if p_full.returncode == 0 and p_full.stdout.strip():
                (tdir / "dconf_full_reference.ini").write_text(p_full.stdout, encoding="utf-8")

        if shutil.which("crontab"):
            p_cron = subprocess.run(["crontab", "-l"], capture_output=True, text=True, check=False)
            if p_cron.returncode == 0 and p_cron.stdout.strip():
                (tdir / "user_crontab.txt").write_text(p_cron.stdout, encoding="utf-8")

        has_sysconfig = False
        if not options.skip_privileged:
            try:
                cmd_sys = build_privileged_cmd("backup-sysconfig")
                log("Capturing system configs (hosts, Wi-Fi, APT sources, custom systemd)...")
                sys_tar = tdir / "sysconfig.tar"
                with sys_tar.open("wb") as fh:
                    p_sys = subprocess.run(cmd_sys, stdout=fh, stderr=subprocess.PIPE, check=False)
                if p_sys.returncode == 0 and sys_tar.stat().st_size > 0:
                    has_sysconfig = True
                else:
                    sys_tar.unlink(missing_ok=True)
            except Exception as exc:
                log(f"Warning: could not capture privileged sysconfig: {exc}")

        cmd = ["tar", "-C", td, "-cf", "-", "."]
        size, digest = stream_to_archive(cmd, dest, passphrase, cancel_event, progress_cb)

    notes = "GNOME dconf + crontab" + (" + sysconfig" if has_sysconfig else "")
    return ModuleRecord(
        id=BackupModuleId.SYSTEM_GNOME.value,
        filename=f"modules/{filename}",
        encrypted=options.encrypt,
        size_bytes=size,
        sha256=digest,
        item_count=1,
        notes=notes,
        extra={"has_sysconfig": has_sysconfig},
    )


def restore_system_gnome(
    record: ModuleRecord,
    backup_dir: Path,
    passphrase: Optional[str],
    skip_privileged: bool,
    cancel_event: threading.Event,
    log: LogFn,
    apt_ref_dir: Optional[Path] = None,
) -> None:
    src = backup_dir / record.filename
    with tempfile.TemporaryDirectory(prefix="udm_rsys_") as td:
        tdir = Path(td)
        stream_from_archive(
            src,
            ["tar", "-C", td, "-xf", "-"],
            passphrase=passphrase if record.encrypted else None,
            cancel_event=cancel_event,
        )

        # Load safe GNOME dconf subtrees
        safe_dir = tdir / "dconf_safe"
        if safe_dir.is_dir() and shutil.which("dconf"):
            for ini in sorted(safe_dir.glob("*.ini")):
                stem = ini.stem
                for dpath in SAFE_DCONF_PATHS:
                    if stem.endswith(dpath.strip("/").replace("/", "_")):
                        data = ini.read_bytes()
                        subprocess.run(["dconf", "load", dpath], input=data, check=False)
                        log(f"Restored GNOME settings: {dpath}")
                        break

        # Restore user crontab
        cron_file = tdir / "user_crontab.txt"
        if cron_file.is_file() and shutil.which("crontab"):
            subprocess.run(["crontab", str(cron_file)], check=False)
            log("Restored user crontab")

        # Restore privileged sysconfig (old APT sources go to reference dir only)
        sys_tar = tdir / "sysconfig.tar"
        if sys_tar.is_file() and not skip_privileged:
            try:
                extra_args = ["--apt-ref-dir", str(apt_ref_dir)] if apt_ref_dir else []
                cmd = build_privileged_cmd("restore-sysconfig", extra_args)
                with sys_tar.open("rb") as fh:
                    p = subprocess.run(cmd, stdin=fh, capture_output=True, check=False)
                if p.returncode == 0:
                    log("Restored /etc/hosts, Wi-Fi profiles, custom systemd units, and /usr/local/bin CLI tools.")
                    if apt_ref_dir and apt_ref_dir.exists():
                        log(f"Saved Ubuntu 24 APT sources for safe reference in {apt_ref_dir}")
                else:
                    log(f"Warning: sysconfig restore returned {p.returncode}: {p.stderr.decode(errors='ignore')}")
            except Exception as exc:
                log(f"Warning: sysconfig restore failed: {exc}")


def restore_user_shell(source_shell: str, skip_privileged: bool, log: LogFn) -> None:
    """Restore default login shell (e.g. zsh) if installed and different from current."""
    if not source_shell:
        return
    import getpass
    import pwd

    try:
        pw = pwd.getpwuid(os.getuid())
        current_shell = pw.pw_shell
        username = pw.pw_name
    except Exception:
        username = getpass.getuser()
        current_shell = os.environ.get("SHELL", "")

    if current_shell == source_shell:
        return

    shells_file = Path("/etc/shells")
    allowed: set[str] = set()
    if shells_file.is_file():
        allowed = {
            line.strip()
            for line in shells_file.read_text(encoding="utf-8", errors="ignore").splitlines()
            if line.strip() and not line.strip().startswith("#")
        }

    if source_shell not in allowed or not os.access(source_shell, os.X_OK):
        log(f"Note: previous login shell ({source_shell}) is not installed yet; run 'chsh -s {source_shell}' after installing it.")
        return

    if skip_privileged:
        log(f"Note: skipping shell change to {source_shell} (unprivileged mode); run 'chsh -s {source_shell}'.")
        return

    try:
        rc, _out, err = run_privileged_json("set-user-shell", ["--username", username, "--shell", source_shell])
        if rc == 0:
            log(f"Restored login shell to {source_shell} (takes effect on next login).")
        else:
            log(f"Warning: could not set login shell to {source_shell}: {err}")
    except Exception as exc:
        log(f"Warning: could not set login shell to {source_shell}: {exc}")


def backup_home_module(
    mod_id: BackupModuleId,
    home_dir: Path,
    entries: list[str],
    modules_dir: Path,
    options: BackupOptions,
    cancel_event: threading.Event,
    log: LogFn,
    progress_cb: Optional[ProgressBytesFn],
) -> ModuleRecord:
    return _backup_home_subset(mod_id, home_dir, entries, modules_dir, options, cancel_event, log, progress_cb)


def restore_home_module(
    record: ModuleRecord,
    backup_dir: Path,
    target_home: Path,
    passphrase: Optional[str],
    rollback_dir: Optional[Path],
    cancel_event: threading.Event,
    log: LogFn,
    progress_cb: Optional[ProgressBytesFn],
) -> None:
    _restore_home_subset(record, backup_dir, target_home, passphrase, rollback_dir, cancel_event, log, progress_cb)
