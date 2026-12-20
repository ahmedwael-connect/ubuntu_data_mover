"""Headless CLI for Ubuntu Data Mover."""

from __future__ import annotations

import argparse
import getpass
import sys
from pathlib import Path

from ubuntu_data_mover.core.drives import list_external_drives
from ubuntu_data_mover.core.engine import BackupEngine, RestoreEngine
from ubuntu_data_mover.core.models import (
    BackupManifest,
    BackupModuleId,
    BackupOptions,
    RestoreOptions,
    format_bytes,
)


def _parse_modules(raw: str | None) -> list[BackupModuleId]:
    if not raw:
        return list(BackupModuleId)
    out: list[BackupModuleId] = []
    for part in raw.split(","):
        val = part.strip()
        if not val:
            continue
        out.append(BackupModuleId(val))
    return out


def _cmd_scan(args: argparse.Namespace) -> int:
    custom = [Path(p) for p in (args.path or [])]
    drives = list_external_drives(include_custom_paths=custom)
    if not drives:
        print("No external drives detected.")
        return 0
    for d in drives:
        print(f"{d.display_name} -> {d.mountpoint} ({format_bytes(d.free_bytes)} free / {format_bytes(d.total_bytes)})")
        for b in d.detected_backups:
            enc = "encrypted" if b.encrypted else "plain"
            print(f"  [BACKUP] {b.backup_id} | {b.source_os} | {format_bytes(b.total_size_bytes)} | {enc}")
    return 0


def _cmd_backup(args: argparse.Namespace) -> int:
    passphrase = args.passphrase or ""
    if args.encrypt and not passphrase:
        passphrase = getpass.getpass("Encryption passphrase: ")
    options = BackupOptions(
        dest_mountpoint=Path(args.dest),
        modules=_parse_modules(args.modules),
        exclude_caches=not args.no_exclude_caches,
        exclude_dev_artifacts=args.exclude_dev_artifacts,
        custom_excludes=list(args.exclude or []),
        encrypt=args.encrypt,
        passphrase=passphrase,
        copy_tool_bundle=not args.no_copy_tool,
        verify_after_backup=not args.no_verify_after,
        source_home=Path(args.source_home) if args.source_home else None,
        skip_privileged=args.skip_privileged,
    )
    engine = BackupEngine()
    res = engine.run(
        options,
        progress_cb=lambda f, s: print(f"\r[{int(f * 100):3d}%] {s}", end="", flush=True),
        log_cb=lambda m: print(f"\n{m}"),
    )
    print()
    return 0 if res.success else 1


def _cmd_verify(args: argparse.Namespace) -> int:
    bdir = Path(args.backup)
    mf = BackupManifest.load_and_validate(bdir / "manifest.json")
    passphrase = args.passphrase or ""
    if mf.encrypted and not passphrase:
        passphrase = getpass.getpass("Backup passphrase: ")
    engine = RestoreEngine()
    res = engine.verify_backup(bdir, passphrase=passphrase, log_cb=print)
    if not res.success:
        print(f"FAILED: {res.message}", file=sys.stderr)
        for e in res.errors:
            print(f"  - {e}", file=sys.stderr)
        return 1
    print(res.message)
    return 0


def _cmd_restore(args: argparse.Namespace) -> int:
    bdir = Path(args.backup)
    mf = BackupManifest.load_and_validate(bdir / "manifest.json")
    passphrase = args.passphrase or ""
    if mf.encrypted and not passphrase:
        passphrase = getpass.getpass("Backup passphrase: ")
    mods = _parse_modules(args.modules) if args.modules else [
        BackupModuleId(m.id) for m in mf.modules if m.id in BackupModuleId._value2member_map_
    ]
    options = RestoreOptions(
        backup_dir=bdir,
        modules=mods,
        target_home=Path(args.target_home) if args.target_home else None,
        passphrase=passphrase,
        verify_checksums=not args.no_verify,
        create_rollback_snapshot=not args.no_snapshot,
        skip_privileged=args.skip_privileged,
    )
    engine = RestoreEngine()
    res = engine.run(
        options,
        progress_cb=lambda f, s: print(f"\r[{int(f * 100):3d}%] {s}", end="", flush=True),
        log_cb=lambda m: print(f"\n{m}"),
    )
    print()
    return 0 if res.success else 1


def main() -> int:
    parser = argparse.ArgumentParser(description="Ubuntu Data Mover CLI")
    sub = parser.add_subparsers(dest="command", required=True)

    p_scan = sub.add_parser("scan", help="List external drives and detected backups")
    p_scan.add_argument("--path", action="append", help="Extra folder to inspect")

    p_bak = sub.add_parser("backup", help="Create a backup on a destination drive/folder")
    p_bak.add_argument("--dest", required=True)
    p_bak.add_argument("--modules", default=None, help="Comma-separated module IDs")
    p_bak.add_argument("--source-home", default=None)
    p_bak.add_argument("--encrypt", action="store_true")
    p_bak.add_argument("--passphrase", default=None)
    p_bak.add_argument("--no-exclude-caches", action="store_true")
    p_bak.add_argument("--exclude-dev-artifacts", action="store_true")
    p_bak.add_argument("--exclude", action="append", help="Top-level home folder/file name to exclude")
    p_bak.add_argument("--no-copy-tool", action="store_true")
    p_bak.add_argument("--no-verify-after", action="store_true")
    p_bak.add_argument("--skip-privileged", action="store_true")

    p_ver = sub.add_parser("verify", help="Verify a backup's checksums and passphrase")
    p_ver.add_argument("--backup", required=True)
    p_ver.add_argument("--passphrase", default=None)

    p_res = sub.add_parser("restore", help="Restore a backup safely")
    p_res.add_argument("--backup", required=True)
    p_res.add_argument("--target-home", default=None)
    p_res.add_argument("--modules", default=None)
    p_res.add_argument("--passphrase", default=None)
    p_res.add_argument("--no-verify", action="store_true")
    p_res.add_argument("--no-snapshot", action="store_true")
    p_res.add_argument("--skip-privileged", action="store_true")

    args = parser.parse_args()
    return {
        "scan": _cmd_scan,
        "backup": _cmd_backup,
        "verify": _cmd_verify,
        "restore": _cmd_restore,
    }[args.command](args)


if __name__ == "__main__":
    raise SystemExit(main())
