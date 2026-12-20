"""End-to-end backup & restore tests simulating a full Ubuntu migration."""

from __future__ import annotations

import os
import stat
import tempfile
import unittest
from pathlib import Path

from ubuntu_data_mover import TOOL_DIR_NAME
from ubuntu_data_mover.core.drives import scan_drive_for_backups
from ubuntu_data_mover.core.engine import BackupEngine, RestoreEngine
from ubuntu_data_mover.core.models import BackupModuleId, BackupOptions, RestoreOptions


def _build_fake_home(home: Path) -> None:
    ssh = home / ".ssh"
    ssh.mkdir(parents=True)
    os.chmod(ssh, 0o700)
    priv = ssh / "id_ed25519"
    priv.write_text("PRIVATE-KEY-DATA", encoding="utf-8")
    os.chmod(priv, 0o600)
    pub = ssh / "id_ed25519.pub"
    pub.write_text("ssh-ed25519 AAAA test@ubuntu", encoding="utf-8")
    os.chmod(pub, 0o644)
    (ssh / "config").write_text("Host github.com\n  User git\n", encoding="utf-8")

    (home / ".bashrc").write_text("export FOO=bar\n", encoding="utf-8")
    cfg = home / ".config" / "myapp"
    cfg.mkdir(parents=True)
    (cfg / "settings.json").write_text('{"theme":"dark"}', encoding="utf-8")

    # Caches that should be excluded by default
    cache = home / ".cache" / "big"
    cache.mkdir(parents=True)
    (cache / "junk.bin").write_bytes(b"X" * 4096)

    npm = home / ".npm"
    npm.mkdir(parents=True)
    (npm / "index").write_text("npm-cache", encoding="utf-8")

    # Workspace with symlink + optional node_modules
    proj = home / "workspace" / "demo"
    proj.mkdir(parents=True)
    (proj / "main.py").write_text("print('hi')\n", encoding="utf-8")
    os.symlink("main.py", proj / "latest.py")
    nm = proj / "node_modules" / "pkg"
    nm.mkdir(parents=True)
    (nm / "index.js").write_text("module.exports={}", encoding="utf-8")


class TestBackupRestoreE2E(unittest.TestCase):
    def test_plain_backup_and_safe_restore_with_rollback(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            src_home = root / "src_home"
            hdd = root / "hdd"
            dst_home = root / "dst_home"
            src_home.mkdir()
            hdd.mkdir()
            dst_home.mkdir()
            _build_fake_home(src_home)

            # Existing conflicting dotfile on fresh Ubuntu 26
            (dst_home / ".bashrc").write_text("# default ubuntu 26 bashrc\n", encoding="utf-8")

            b_opts = BackupOptions(
                dest_mountpoint=hdd,
                modules=[
                    BackupModuleId.SECURITY,
                    BackupModuleId.DOTFILES_DEV,
                    BackupModuleId.HOME_FILES,
                ],
                exclude_caches=True,
                exclude_dev_artifacts=True,
                encrypt=False,
                copy_tool_bundle=True,
                source_home=src_home,
                skip_privileged=True,
            )
            b_res = BackupEngine().run(b_opts)
            self.assertTrue(b_res.success, b_res.message)
            self.assertIsNotNone(b_res.backup_dir)

            # Self-carrying tool bundle copied onto HDD
            self.assertTrue((hdd / TOOL_DIR_NAME / "install.sh").is_file())
            self.assertTrue((hdd / TOOL_DIR_NAME / "run.sh").is_file())

            # Drive auto-detection finds the backup
            detected = scan_drive_for_backups(hdd)
            self.assertEqual(len(detected), 1)
            assert detected[0].backup_dir is not None

            # Restore onto dst_home
            r_opts = RestoreOptions(
                backup_dir=detected[0].backup_dir,
                modules=[
                    BackupModuleId.SECURITY,
                    BackupModuleId.DOTFILES_DEV,
                    BackupModuleId.HOME_FILES,
                ],
                target_home=dst_home,
                verify_checksums=True,
                create_rollback_snapshot=True,
                skip_privileged=True,
            )
            r_res = RestoreEngine().run(r_opts)
            self.assertTrue(r_res.success, r_res.message)

            # Rollback snapshot preserved old .bashrc
            self.assertIsNotNone(r_res.rollback_dir)
            assert r_res.rollback_dir is not None
            self.assertIn("default ubuntu 26", (r_res.rollback_dir / ".bashrc").read_text(encoding="utf-8"))

            # Restored files match source
            self.assertEqual((dst_home / ".bashrc").read_text(encoding="utf-8"), "export FOO=bar\n")
            self.assertEqual((dst_home / "workspace/demo/main.py").read_text(encoding="utf-8"), "print('hi')\n")
            self.assertTrue((dst_home / "workspace/demo/latest.py").is_symlink())

            # Exclusions honored
            self.assertFalse((dst_home / ".cache").exists())
            self.assertFalse((dst_home / ".npm").exists())
            self.assertFalse((dst_home / "workspace/demo/node_modules").exists())

            # Strict SSH permissions enforced
            self.assertEqual(stat.S_IMODE((dst_home / ".ssh").stat().st_mode), 0o700)
            self.assertEqual(stat.S_IMODE((dst_home / ".ssh/id_ed25519").stat().st_mode), 0o600)
            self.assertEqual(stat.S_IMODE((dst_home / ".ssh/config").stat().st_mode), 0o600)
            self.assertEqual(stat.S_IMODE((dst_home / ".ssh/id_ed25519.pub").stat().st_mode), 0o644)

    def test_encrypted_backup_wrong_passphrase_and_tamper_detection(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            src_home = root / "src_home"
            hdd = root / "hdd"
            dst_home = root / "dst_home"
            src_home.mkdir()
            hdd.mkdir()
            dst_home.mkdir()
            _build_fake_home(src_home)

            b_opts = BackupOptions(
                dest_mountpoint=hdd,
                modules=[BackupModuleId.SECURITY],
                encrypt=True,
                passphrase="correct-horse-battery-staple",
                copy_tool_bundle=False,
                source_home=src_home,
                skip_privileged=True,
            )
            b_res = BackupEngine().run(b_opts)
            self.assertTrue(b_res.success, b_res.message)
            assert b_res.backup_dir is not None

            # Wrong passphrase rejected before touching dst_home
            bad_res = RestoreEngine().run(
                RestoreOptions(
                    backup_dir=b_res.backup_dir,
                    modules=[BackupModuleId.SECURITY],
                    target_home=dst_home,
                    passphrase="wrong",
                    skip_privileged=True,
                )
            )
            self.assertFalse(bad_res.success)
            self.assertFalse((dst_home / ".ssh").exists())

            # Correct passphrase restores cleanly
            ok_res = RestoreEngine().run(
                RestoreOptions(
                    backup_dir=b_res.backup_dir,
                    modules=[BackupModuleId.SECURITY],
                    target_home=dst_home,
                    passphrase="correct-horse-battery-staple",
                    skip_privileged=True,
                )
            )
            self.assertTrue(ok_res.success, ok_res.message)
            self.assertEqual((dst_home / ".ssh/id_ed25519").read_text(encoding="utf-8"), "PRIVATE-KEY-DATA")

            # Tampering archive breaks SHA-256 verification
            arch = next((b_res.backup_dir / "modules").glob("security.tar.zst.enc"))
            arch.write_bytes(arch.read_bytes() + b"TAMPER")
            tamper_res = RestoreEngine().verify_backup(
                b_res.backup_dir,
                passphrase="correct-horse-battery-staple",
            )
            self.assertFalse(tamper_res.success)


if __name__ == "__main__":
    unittest.main()
