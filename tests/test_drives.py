"""Unit tests for lsblk parsing and backup discovery."""

from __future__ import annotations

import tempfile
import unittest
from pathlib import Path

from ubuntu_data_mover import BACKUPS_DIR_NAME, MANIFEST_NAME
from ubuntu_data_mover.core.drives import parse_lsblk_json, scan_drive_for_backups
from ubuntu_data_mover.core.models import BackupManifest


class TestDrives(unittest.TestCase):
    def test_parse_lsblk_filters_external_drives_only(self) -> None:
        sample = {
            "blockdevices": [
                {
                    "name": "loop0",
                    "type": "loop",
                    "size": 1000,
                    "mountpoint": "/snap/core24/1",
                },
                {
                    "name": "nvme0n1",
                    "type": "disk",
                    "tran": "nvme",
                    "rm": False,
                    "hotplug": False,
                    "children": [
                        {"name": "nvme0n1p1", "type": "part", "mountpoint": "/boot/efi", "fstype": "vfat"},
                        {"name": "nvme0n1p4", "type": "part", "mountpoint": "/", "fstype": "ext4"},
                    ],
                },
                {
                    "name": "sda",
                    "type": "disk",
                    "tran": "usb",
                    "rm": False,
                    "hotplug": True,
                    "children": [
                        {
                            "name": "sda1",
                            "type": "part",
                            "label": "MyHDD",
                            "fstype": "ntfs",
                            "size": 1000000000000,
                            "mountpoint": "/media/ahmed/MyHDD",
                        }
                    ],
                },
            ]
        }
        drives = parse_lsblk_json(
            sample,
            space_fn=lambda _p: (1000, 750),
            scan_fn=lambda _p: [],
        )
        self.assertEqual(len(drives), 1)
        self.assertEqual(drives[0].device, "/dev/sda1")
        self.assertEqual(drives[0].label, "MyHDD")
        self.assertEqual(drives[0].fstype, "ntfs")
        self.assertEqual(drives[0].free_bytes, 750)

    def test_scan_drive_ignores_invalid_manifests(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            hdd = Path(td)
            valid_dir = hdd / BACKUPS_DIR_NAME / "pc_20261220_120000"
            valid_dir.mkdir(parents=True)
            mf = BackupManifest(
                backup_id="pc_20261220_120000",
                created_at="2026-12-20T12:00:00+00:00",
                source_os="Ubuntu 24.04.4 LTS",
                source_hostname="pc",
                source_username="ahmed",
                source_uid=1000,
                encrypted=False,
                exclusions={},
                modules=[],
            )
            mf.save_atomic(valid_dir / MANIFEST_NAME)

            # Unrelated/partial folder
            bad_dir = hdd / BACKUPS_DIR_NAME / "incomplete_dir"
            bad_dir.mkdir(parents=True)
            (bad_dir / MANIFEST_NAME).write_text('{"foo": "bar"}', encoding="utf-8")

            found = scan_drive_for_backups(hdd)
            self.assertEqual(len(found), 1)
            self.assertEqual(found[0].backup_id, "pc_20261220_120000")


if __name__ == "__main__":
    unittest.main()
