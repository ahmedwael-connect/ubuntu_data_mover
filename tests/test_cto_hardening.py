"""Tests for v1.1.0 CTO hardening features."""

from __future__ import annotations

import os
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

from ubuntu_data_mover import MANIFEST_NAME, TOOL_DIR_NAME
from ubuntu_data_mover.core.engine import BackupEngine, copy_tool_bundle_to_hdd
from ubuntu_data_mover.core.models import BackupManifest, BackupModuleId, BackupOptions
from ubuntu_data_mover.core.modules import classify_home_entries, snapshot_existing_targets


class TestCTOHardening(unittest.TestCase):
    def test_installed_deb_layout_bundle_copy(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            # Simulate /usr/lib/ubuntu-data-mover/ubuntu_data_mover
            installed_base = root / "usr" / "lib" / "ubuntu-data-mover"
            pkg_dir = installed_base / "ubuntu_data_mover"
            pkg_dir.mkdir(parents=True)
            (pkg_dir / "__init__.py").write_text('__version__ = "1.1.0"\n', encoding="utf-8")
            (installed_base / "data").mkdir()
            (installed_base / "data" / "ubuntu-data-mover.svg").write_text("<svg/>", encoding="utf-8")
            (installed_base / "scripts").mkdir()
            (installed_base / "scripts" / "install.sh").write_text("#!/bin/sh\necho ok\n", encoding="utf-8")

            hdd = root / "hdd"
            hdd.mkdir()
            logs: list[str] = []
            out = copy_tool_bundle_to_hdd(hdd, logs.append, package_root=pkg_dir)
            self.assertEqual(out, hdd / TOOL_DIR_NAME)
            self.assertTrue((hdd / TOOL_DIR_NAME / "src" / "ubuntu_data_mover" / "__init__.py").is_file())
            self.assertTrue((hdd / TOOL_DIR_NAME / "data" / "ubuntu-data-mover.svg").is_file())
            self.assertTrue((hdd / TOOL_DIR_NAME / "install.sh").is_file())
            self.assertTrue((hdd / TOOL_DIR_NAME / "run.sh").is_file())

    def test_preflight_space_check_rejects_tiny_drive(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            src_home = root / "home"
            hdd = root / "hdd"
            src_home.mkdir()
            hdd.mkdir()
            (src_home / "data.bin").write_bytes(b"A" * (2 * 1024 * 1024))

            fake_stat = SimpleNamespace(f_bavail=10, f_frsize=4096)  # ~40 KB free
            with patch("ubuntu_data_mover.core.engine.os.statvfs", return_value=fake_stat):
                res = BackupEngine().run(
                    BackupOptions(
                        dest_mountpoint=hdd,
                        modules=[BackupModuleId.HOME_FILES],
                        source_home=src_home,
                        copy_tool_bundle=False,
                        skip_privileged=True,
                    )
                )
            self.assertFalse(res.success)
            self.assertIn("Insufficient space", res.message)

    def test_custom_excludes_and_source_shell_and_verify_after(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            src_home = root / "home"
            hdd = root / "hdd"
            src_home.mkdir()
            hdd.mkdir()
            (src_home / "keep_me").mkdir()
            (src_home / "keep_me" / "a.txt").write_text("keep", encoding="utf-8")
            (src_home / "Downloads").mkdir()
            (src_home / "Downloads" / "iso.bin").write_bytes(b"B" * 2048)

            classified = classify_home_entries(src_home, exclude_caches=True, custom_excludes=["Downloads"])
            self.assertIn("keep_me", classified[BackupModuleId.HOME_FILES])
            self.assertNotIn("Downloads", classified[BackupModuleId.HOME_FILES])

            logs: list[str] = []
            res = BackupEngine().run(
                BackupOptions(
                    dest_mountpoint=hdd,
                    modules=[BackupModuleId.HOME_FILES],
                    custom_excludes=["Downloads"],
                    verify_after_backup=True,
                    copy_tool_bundle=False,
                    source_home=src_home,
                    skip_privileged=True,
                ),
                log_cb=logs.append,
            )
            self.assertTrue(res.success, res.message)
            self.assertTrue(any("read-back verification" in l.lower() for l in logs))
            assert res.backup_dir is not None
            mf = BackupManifest.load_and_validate(res.backup_dir / MANIFEST_NAME)
            self.assertEqual(mf.modules[0].extra.get("entries"), ["keep_me"])
            self.assertEqual(mf.exclusions.get("custom_excludes"), ["Downloads"])
            self.assertTrue(isinstance(mf.source_shell, str))

    def test_smart_rollback_skips_oversized_dir(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            target_home = root / "target"
            rollback = root / "rollback"
            target_home.mkdir()
            rollback.mkdir()

            big = target_home / "big_proj"
            big.mkdir()
            (big / "blob.bin").write_bytes(b"Z" * 10240)
            small = target_home / "small.txt"
            small.write_text("hi", encoding="utf-8")

            logs: list[str] = []
            count = snapshot_existing_targets(
                target_home,
                ["big_proj", "small.txt"],
                rollback,
                logs.append,
                max_dir_bytes=1024,
            )
            self.assertEqual(count, 1)
            self.assertTrue((rollback / "small.txt").is_file())
            self.assertFalse((rollback / "big_proj").exists())
            self.assertTrue(any("Skipping rollback snapshot" in l for l in logs))


if __name__ == "__main__":
    unittest.main()
