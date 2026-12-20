"""BackupEngine and RestoreEngine orchestrating safe migrations."""

from __future__ import annotations

import getpass
import os
import pwd
import shutil
import socket
import threading
from datetime import datetime
from pathlib import Path
from typing import Callable, Optional

from ubuntu_data_mover import (
    BACKUPS_DIR_NAME,
    CHECKSUMS_NAME,
    MANIFEST_NAME,
    TOOL_DIR_NAME,
)
from ubuntu_data_mover.core.crypto import (
    PipelineCancelled,
    sha256_file,
    verify_passphrase_sentinel,
    write_passphrase_sentinel,
)
from ubuntu_data_mover.core.models import (
    BackupManifest,
    BackupModuleId,
    BackupOptions,
    MODULE_META,
    ModuleRecord,
    OperationResult,
    RESTORE_ORDER,
    RestoreOptions,
    detect_os_pretty_name,
    format_bytes,
    utc_now_iso,
)
from ubuntu_data_mover.core.modules import (
    backup_docker,
    backup_home_module,
    backup_packages,
    backup_postgresql,
    backup_system_gnome,
    classify_home_entries,
    estimate_module_sizes,
    restore_docker,
    restore_home_module,
    restore_packages,
    restore_postgresql,
    restore_system_gnome,
    restore_user_shell,
)

ProgressCb = Callable[[float, str], None]
LogCb = Callable[[str], None]


def copy_tool_bundle_to_hdd(
    dest_mountpoint: Path,
    log: LogCb,
    package_root: Optional[Path] = None,
) -> Optional[Path]:
    """Copy self-carrying tool bundle (.deb + install.sh + runnable source) onto the HDD.

    Handles both the source repository layout (`<repo>/src/ubuntu_data_mover/...`)
    and the installed `.deb` layout (`/usr/lib/ubuntu-data-mover/ubuntu_data_mover/...`).
    """
    tool_dir = dest_mountpoint / TOOL_DIR_NAME
    try:
        tool_dir.mkdir(parents=True, exist_ok=True)
        # Resolve package directory (ubuntu_data_mover/)
        pkg_dir = package_root or Path(__file__).resolve().parents[1]
        parent_dir = pkg_dir.parent  # either <repo>/src or /usr/lib/ubuntu-data-mover

        is_repo_layout = parent_dir.name == "src" and (parent_dir.parent / "scripts").is_dir()
        if is_repo_layout:
            repo_root = parent_dir.parent
            dist_dir = repo_root / "dist"
            if dist_dir.is_dir():
                for deb in dist_dir.glob("ubuntu-data-mover_*.deb"):
                    shutil.copy2(deb, tool_dir / deb.name)

            install_sh = repo_root / "scripts" / "install.sh"
            if install_sh.is_file():
                dst_sh = tool_dir / "install.sh"
                shutil.copy2(install_sh, dst_sh)
                try:
                    os.chmod(dst_sh, 0o755)
                except OSError:
                    pass

            for rel_dir in ("src", "bin", "data"):
                src_sub = repo_root / rel_dir
                if src_sub.is_dir():
                    dst_sub = tool_dir / rel_dir
                    if dst_sub.exists():
                        shutil.rmtree(dst_sub)
                    shutil.copytree(src_sub, dst_sub)
        else:
            # Installed .deb layout: /usr/lib/ubuntu-data-mover/ubuntu_data_mover
            src_out = tool_dir / "src" / "ubuntu_data_mover"
            if src_out.exists():
                shutil.rmtree(src_out)
            src_out.parent.mkdir(parents=True, exist_ok=True)
            shutil.copytree(pkg_dir, src_out)

            # Copy privileged helper from /usr/libexec or sibling bin/
            helper_candidates = [
                Path("/usr/libexec/ubuntu-data-mover-privileged"),
                parent_dir / "bin" / "ubuntu-data-mover-privileged",
            ]
            for hsrc in helper_candidates:
                if hsrc.is_file():
                    bin_out = tool_dir / "bin"
                    bin_out.mkdir(parents=True, exist_ok=True)
                    shutil.copy2(hsrc, bin_out / "ubuntu-data-mover-privileged")
                    break

            data_src = parent_dir / "data"
            if data_src.is_dir():
                data_out = tool_dir / "data"
                if data_out.exists():
                    shutil.rmtree(data_out)
                shutil.copytree(data_src, data_out)

            install_sh = parent_dir / "scripts" / "install.sh"
            if install_sh.is_file():
                dst_sh = tool_dir / "install.sh"
                shutil.copy2(install_sh, dst_sh)
                try:
                    os.chmod(dst_sh, 0o755)
                except OSError:
                    pass

        # Ensure bin helper executable (best-effort on NTFS/exFAT)
        helper_copy = tool_dir / "bin" / "ubuntu-data-mover-privileged"
        if helper_copy.is_file():
            try:
                os.chmod(helper_copy, 0o755)
            except OSError:
                pass

        run_sh = tool_dir / "run.sh"
        run_sh.write_text(
            "#!/usr/bin/env bash\n"
            "set -euo pipefail\n"
            'DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"\n'
            'PYTHONPATH="$DIR/src" exec python3 -m ubuntu_data_mover.ui.app "$@"\n',
            encoding="utf-8",
        )
        try:
            os.chmod(run_sh, 0o755)
        except OSError:
            pass

        readme = tool_dir / "README.txt"
        readme.write_text(
            "Ubuntu Data Mover — Self-Carrying Tool Bundle\n"
            "==============================================\n\n"
            "On your fresh Ubuntu 26 installation:\n"
            "  1. Plug in this drive and open a terminal in this folder.\n"
            "  2. Run:  bash install.sh\n"
            "     (or run directly without installing: bash run.sh)\n"
            "  3. Launch 'Ubuntu Data Mover' from your app menu.\n"
            "  4. It will automatically detect your backup and show the Restore button.\n",
            encoding="utf-8",
        )
        log(f"Copied self-carrying tool bundle to {tool_dir}")
        return tool_dir
    except Exception as exc:
        log(f"Warning: could not copy tool bundle to HDD: {exc}")
        return None


class BackupEngine:
    def __init__(self, cancel_event: Optional[threading.Event] = None) -> None:
        self.cancel_event = cancel_event or threading.Event()

    def run(
        self,
        options: BackupOptions,
        progress_cb: Optional[ProgressCb] = None,
        log_cb: Optional[LogCb] = None,
    ) -> OperationResult:
        log = log_cb or (lambda _m: None)
        prog = progress_cb or (lambda _f, _s: None)
        warnings: list[str] = []

        dest_mount = options.dest_mountpoint
        if not dest_mount.is_dir():
            return OperationResult(success=False, message=f"Destination does not exist: {dest_mount}")

        # Quick writeability probe
        probe = dest_mount / ".udm_write_test"
        try:
            probe.write_text("ok", encoding="utf-8")
            probe.unlink()
        except OSError as exc:
            return OperationResult(success=False, message=f"Destination is not writable: {exc}")

        if options.encrypt and not options.passphrase:
            return OperationResult(success=False, message="Encryption enabled, but passphrase is empty.")

        home_dir = options.source_home or Path.home()
        selected = list(options.modules)

        # Pre-flight HDD free-space check (conservative 0.75x compression estimate)
        home_mods = [
            m for m in selected
            if m in (BackupModuleId.SECURITY, BackupModuleId.DOTFILES_DEV, BackupModuleId.HOME_FILES)
        ]
        if home_mods:
            prog(0.0, "Checking destination free space...")
            estimates = estimate_module_sizes(
                home_dir,
                exclude_caches=options.exclude_caches,
                custom_excludes=options.custom_excludes,
            )
            est_total = sum(estimates.get(m, 0) for m in home_mods)
            buffer_bytes = 512 * 1024 * 1024 if est_total >= 100 * 1024 * 1024 else 0
            required_bytes = int(est_total * 0.75) + buffer_bytes
            try:
                st = os.statvfs(dest_mount)
                free_bytes = int(st.f_bavail * st.f_frsize)
            except OSError:
                free_bytes = required_bytes  # cannot inspect; proceed
            if free_bytes < required_bytes:
                return OperationResult(
                    success=False,
                    message=(
                        f"Insufficient space on {dest_mount}: estimated ~{format_bytes(required_bytes)} "
                        f"needed, only {format_bytes(free_bytes)} free."
                    ),
                )
            log(f"Free-space check OK: {format_bytes(free_bytes)} available (est. ~{format_bytes(required_bytes)} needed)")

        hostname = socket.gethostname()
        username = getpass.getuser()
        try:
            source_shell = pwd.getpwuid(os.getuid()).pw_shell
        except Exception:
            source_shell = os.environ.get("SHELL", "")
        timestamp = datetime.now().strftime("%Y%m%d_%H%M%S")
        backup_id = f"{hostname}_{timestamp}"
        backup_dir = dest_mount / BACKUPS_DIR_NAME / backup_id
        modules_dir = backup_dir / "modules"
        modules_dir.mkdir(parents=True, exist_ok=True)

        log(f"Starting backup '{backup_id}' to {backup_dir}")
        if options.encrypt:
            write_passphrase_sentinel(backup_dir, options.passphrase)
            log("AES-256-CBC (PBKDF2 200k) encryption enabled.")

        classified = classify_home_entries(
            home_dir,
            exclude_caches=options.exclude_caches,
            custom_excludes=options.custom_excludes,
        )
        total_steps = max(len(selected) + (2 if options.verify_after_backup else 1), 1)
        records: list[ModuleRecord] = []

        try:
            for idx, mod_id in enumerate(selected):
                if self.cancel_event.is_set():
                    raise PipelineCancelled("Backup cancelled by user")

                meta = MODULE_META[mod_id]
                base_frac = idx / total_steps
                prog(base_frac, f"Backing up {meta.title}...")
                log(f"[{idx + 1}/{len(selected)}] {meta.title}")

                def _byte_cb(n: int, _label: str = meta.title, _bf: float = base_frac) -> None:
                    prog(min(_bf + 0.01, 0.94), f"{_label}: {format_bytes(n)} written")

                rec: Optional[ModuleRecord] = None
                if mod_id in (BackupModuleId.SECURITY, BackupModuleId.DOTFILES_DEV, BackupModuleId.HOME_FILES):
                    rec = backup_home_module(
                        mod_id,
                        home_dir,
                        classified[mod_id],
                        modules_dir,
                        options,
                        self.cancel_event,
                        log,
                        _byte_cb,
                    )
                elif mod_id == BackupModuleId.PACKAGES:
                    rec = backup_packages(modules_dir, options, self.cancel_event, log, _byte_cb)
                elif mod_id == BackupModuleId.POSTGRESQL:
                    rec = backup_postgresql(modules_dir, options, self.cancel_event, log, _byte_cb)
                elif mod_id == BackupModuleId.DOCKER:
                    rec = backup_docker(modules_dir, options, self.cancel_event, log, _byte_cb)
                elif mod_id == BackupModuleId.SYSTEM_GNOME:
                    rec = backup_system_gnome(modules_dir, options, self.cancel_event, log, _byte_cb)

                if rec is not None:
                    if not rec.sha256:
                        rec.sha256 = sha256_file(backup_dir / rec.filename, self.cancel_event)
                    records.append(rec)
                    log(f"  -> {rec.filename} ({format_bytes(rec.size_bytes)}) sha256:{rec.sha256[:12]}…")

            prog(0.95, "Writing checksums and manifest...")
            checksums_lines = [f"{r.sha256}  {r.filename}" for r in records]
            (backup_dir / CHECKSUMS_NAME).write_text("\n".join(checksums_lines) + "\n", encoding="utf-8")

            manifest = BackupManifest(
                backup_id=backup_id,
                created_at=utc_now_iso(),
                source_os=detect_os_pretty_name(),
                source_hostname=hostname,
                source_username=username,
                source_uid=os.getuid(),
                source_shell=source_shell,
                encrypted=options.encrypt,
                exclusions={
                    "exclude_caches": options.exclude_caches,
                    "exclude_dev_artifacts": options.exclude_dev_artifacts,
                    "custom_excludes": list(options.custom_excludes),
                },
                modules=records,
                backup_dir=backup_dir,
            )
            # Atomic write LAST so partial backups are never detected as valid
            manifest.save_atomic(backup_dir / MANIFEST_NAME)
            log(f"Manifest saved atomically: {backup_dir / MANIFEST_NAME}")

            if options.copy_tool_bundle:
                prog(0.94, "Copying self-carrying tool bundle to drive...")
                copy_tool_bundle_to_hdd(dest_mount, log)

            if options.verify_after_backup:
                prog(0.96, "Verifying written archives (read-back SHA-256)...")
                log("Running post-backup read-back verification...")
                ver = RestoreEngine(self.cancel_event).verify_backup(
                    backup_dir,
                    passphrase=options.passphrase if options.encrypt else "",
                    log_cb=log,
                )
                if not ver.success:
                    return OperationResult(
                        success=False,
                        message=f"Backup written, but verification FAILED: {ver.message}",
                        backup_dir=backup_dir,
                        errors=ver.errors,
                    )

            total_size = format_bytes(manifest.total_size_bytes)
            prog(1.0, f"Backup complete ({total_size})")
            log(f"Backup finished successfully! Total archive size: {total_size}")
            return OperationResult(
                success=True,
                message=f"Backup completed ({total_size})",
                backup_dir=backup_dir,
                warnings=warnings,
            )
        except PipelineCancelled as exc:
            log(str(exc))
            return OperationResult(success=False, cancelled=True, message=str(exc), backup_dir=backup_dir)
        except Exception as exc:
            log(f"ERROR: {exc}")
            return OperationResult(success=False, message=str(exc), backup_dir=backup_dir, errors=[str(exc)])


class RestoreEngine:
    def __init__(self, cancel_event: Optional[threading.Event] = None) -> None:
        self.cancel_event = cancel_event or threading.Event()

    def verify_backup(
        self,
        backup_dir: Path,
        passphrase: str = "",
        modules: Optional[list[BackupModuleId]] = None,
        log_cb: Optional[LogCb] = None,
    ) -> OperationResult:
        log = log_cb or (lambda _m: None)
        mf_path = backup_dir / MANIFEST_NAME
        try:
            manifest = BackupManifest.load_and_validate(mf_path)
        except Exception as exc:
            return OperationResult(success=False, message=f"Invalid backup manifest: {exc}", errors=[str(exc)])

        if manifest.encrypted:
            if not passphrase:
                return OperationResult(success=False, message="This backup is encrypted. Passphrase is required.")
            if not verify_passphrase_sentinel(backup_dir, passphrase):
                return OperationResult(success=False, message="Incorrect passphrase for this backup.")
            log("Passphrase verified.")

        wanted = {m.value for m in modules} if modules else {m.id for m in manifest.modules}
        errors: list[str] = []
        for rec in manifest.modules:
            if rec.id not in wanted:
                continue
            fpath = backup_dir / rec.filename
            if not fpath.is_file():
                errors.append(f"Missing archive file: {rec.filename}")
                continue
            actual = sha256_file(fpath, self.cancel_event)
            if rec.sha256 and actual != rec.sha256:
                errors.append(f"SHA-256 mismatch for {rec.filename} (expected {rec.sha256[:12]}, got {actual[:12]})")
            else:
                log(f"Verified OK: {rec.filename}")

        if errors:
            return OperationResult(success=False, message="Integrity verification failed", errors=errors)
        return OperationResult(success=True, message="All selected backup archives verified OK", backup_dir=backup_dir)

    def run(
        self,
        options: RestoreOptions,
        progress_cb: Optional[ProgressCb] = None,
        log_cb: Optional[LogCb] = None,
    ) -> OperationResult:
        log = log_cb or (lambda _m: None)
        prog = progress_cb or (lambda _f, _s: None)
        warnings: list[str] = []
        report_lines: list[str] = []

        backup_dir = options.backup_dir
        target_home = options.target_home or Path.home()

        try:
            manifest = BackupManifest.load_and_validate(backup_dir / MANIFEST_NAME)
        except Exception as exc:
            return OperationResult(success=False, message=f"Invalid backup manifest: {exc}", errors=[str(exc)])

        if manifest.encrypted:
            if not options.passphrase:
                return OperationResult(success=False, message="This backup is encrypted. Please enter the passphrase.")
            prog(0.02, "Verifying encryption passphrase...")
            if not verify_passphrase_sentinel(backup_dir, options.passphrase):
                return OperationResult(success=False, message="Incorrect passphrase. Restore aborted safely.")
            log("Passphrase verified successfully.")

        mod_map = manifest.module_map()
        selected_records = [
            mod_map[m.value]
            for m in RESTORE_ORDER
            if m in options.modules and m.value in mod_map
        ]
        if not selected_records:
            return OperationResult(success=False, message="No matching modules selected for restore.")

        stamp = datetime.now().strftime("%Y%m%d_%H%M%S")
        rollback_dir: Optional[Path] = None
        if options.create_rollback_snapshot:
            rollback_dir = target_home / ".ubuntu-mover-pre-restore" / stamp
            rollback_dir.mkdir(parents=True, exist_ok=True)
            log(f"Rollback snapshot directory: {rollback_dir}")

        report_dir = target_home / ".ubuntu-mover-reports"
        report_dir.mkdir(parents=True, exist_ok=True)
        report_path = report_dir / f"restore_{stamp}.txt"

        report_lines.extend([
            "Ubuntu Data Mover — Restore Report",
            f"Backup ID: {manifest.backup_id}",
            f"Source OS: {manifest.source_os} ({manifest.source_hostname})",
            f"Target Home: {target_home}",
            f"Rollback Snapshot: {rollback_dir or 'disabled'}",
            "",
        ])

        try:
            if options.verify_checksums:
                for idx, rec in enumerate(selected_records):
                    if self.cancel_event.is_set():
                        raise PipelineCancelled("Restore cancelled during verification")
                    prog(0.05 + 0.25 * (idx / len(selected_records)), f"Verifying checksum: {rec.id}...")
                    fpath = backup_dir / rec.filename
                    if not fpath.is_file():
                        raise FileNotFoundError(f"Archive missing: {fpath}")
                    actual = sha256_file(fpath, self.cancel_event)
                    if rec.sha256 and actual != rec.sha256:
                        raise ValueError(
                            f"SHA-256 mismatch for {rec.filename}! Expected {rec.sha256[:12]}, got {actual[:12]}"
                        )
                    log(f"SHA-256 OK: {rec.filename}")

            passphrase = options.passphrase if manifest.encrypted else None
            total = len(selected_records)
            for idx, rec in enumerate(selected_records):
                if self.cancel_event.is_set():
                    raise PipelineCancelled("Restore cancelled by user")

                base_frac = 0.30 + 0.68 * (idx / total)
                label = MODULE_META[BackupModuleId(rec.id)].title if rec.id in BackupModuleId._value2member_map_ else rec.id
                prog(base_frac, f"Restoring {label}...")
                log(f"[{idx + 1}/{total}] Restoring {label}")

                def _byte_cb(n: int, _label: str = label, _bf: float = base_frac) -> None:
                    prog(min(_bf + 0.02, 0.96), f"{_label}: {format_bytes(n)} read")

                if rec.id in (
                    BackupModuleId.SECURITY.value,
                    BackupModuleId.DOTFILES_DEV.value,
                    BackupModuleId.HOME_FILES.value,
                ):
                    restore_home_module(
                        rec,
                        backup_dir,
                        target_home,
                        passphrase,
                        rollback_dir,
                        self.cancel_event,
                        log,
                        _byte_cb,
                    )
                elif rec.id == BackupModuleId.PACKAGES.value:
                    restore_packages(
                        rec,
                        backup_dir,
                        passphrase,
                        options.skip_privileged,
                        report_lines,
                        self.cancel_event,
                        log,
                    )
                elif rec.id == BackupModuleId.SYSTEM_GNOME.value:
                    apt_ref_dir = report_dir / f"old_apt_sources_{stamp}"
                    restore_system_gnome(
                        rec,
                        backup_dir,
                        passphrase,
                        options.skip_privileged,
                        self.cancel_event,
                        log,
                        apt_ref_dir=apt_ref_dir,
                    )
                elif rec.id == BackupModuleId.POSTGRESQL.value:
                    restore_postgresql(
                        rec,
                        backup_dir,
                        passphrase,
                        options.skip_privileged,
                        self.cancel_event,
                        log,
                        _byte_cb,
                    )
                elif rec.id == BackupModuleId.DOCKER.value:
                    restore_docker(
                        rec,
                        backup_dir,
                        passphrase,
                        options.skip_privileged,
                        self.cancel_event,
                        log,
                        _byte_cb,
                    )
                report_lines.append(f"[OK] {label} ({rec.filename})")

            if manifest.source_shell and any(
                r.id in (BackupModuleId.DOTFILES_DEV.value, BackupModuleId.SYSTEM_GNOME.value)
                for r in selected_records
            ):
                restore_user_shell(manifest.source_shell, options.skip_privileged, log)

            report_path.write_text("\n".join(report_lines) + "\n", encoding="utf-8")
            prog(1.0, "Restore complete!")
            log(f"Restore finished safely! Report written to {report_path}")
            return OperationResult(
                success=True,
                message="Restore completed safely!",
                backup_dir=backup_dir,
                rollback_dir=rollback_dir,
                report_path=report_path,
                warnings=warnings,
            )
        except PipelineCancelled as exc:
            log(str(exc))
            return OperationResult(
                success=False,
                cancelled=True,
                message=str(exc),
                backup_dir=backup_dir,
                rollback_dir=rollback_dir,
                report_path=report_path,
            )
        except Exception as exc:
            log(f"ERROR: {exc}")
            report_lines.append(f"[ERROR] {exc}")
            report_path.write_text("\n".join(report_lines) + "\n", encoding="utf-8")
            return OperationResult(
                success=False,
                message=str(exc),
                backup_dir=backup_dir,
                rollback_dir=rollback_dir,
                report_path=report_path,
                errors=[str(exc)],
            )
