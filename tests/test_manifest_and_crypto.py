"""Unit tests for manifest validation, streaming compression, and AES-256 encryption."""

from __future__ import annotations

import os
import tempfile
import unittest
from pathlib import Path

from ubuntu_data_mover import MAGIC_ID, MANIFEST_NAME
from ubuntu_data_mover.core.crypto import (
    sha256_file,
    stream_from_archive,
    stream_to_archive,
    verify_passphrase_sentinel,
    write_passphrase_sentinel,
)
from ubuntu_data_mover.core.models import BackupManifest, ModuleRecord


class TestManifestAndCrypto(unittest.TestCase):
    def test_manifest_atomic_roundtrip_and_magic_check(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            mf_path = root / MANIFEST_NAME
            mf = BackupManifest(
                backup_id="host_20261220_100000",
                created_at="2026-12-20T10:00:00+00:00",
                source_os="Ubuntu 24.04.4 LTS",
                source_hostname="host",
                source_username="ahmed",
                source_uid=1000,
                encrypted=False,
                exclusions={"exclude_caches": True},
                modules=[
                    ModuleRecord(
                        id="security",
                        filename="modules/security.tar.zst",
                        encrypted=False,
                        size_bytes=1234,
                        sha256="abc123",
                        item_count=2,
                    )
                ],
            )
            mf.save_atomic(mf_path)
            loaded = BackupManifest.load_and_validate(mf_path)
            self.assertEqual(loaded.magic_id, MAGIC_ID)
            self.assertEqual(loaded.backup_id, "host_20261220_100000")
            self.assertEqual(loaded.total_size_bytes, 1234)
            self.assertEqual(loaded.backup_dir, root)

            # Corrupt magic_id must be rejected
            bad_path = root / "bad_manifest.json"
            bad_path.write_text('{"magic_id":"wrong","schema_version":1,"backup_id":"x","created_at":"y"}', encoding="utf-8")
            with self.assertRaises(ValueError):
                BackupManifest.load_and_validate(bad_path)

    def test_passphrase_sentinel(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            write_passphrase_sentinel(root, "super-secret-pass!")
            self.assertTrue(verify_passphrase_sentinel(root, "super-secret-pass!"))
            self.assertFalse(verify_passphrase_sentinel(root, "wrong-pass"))

    def test_stream_pack_unpack_plain_and_encrypted(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            base = Path(td)
            src = base / "src"
            src.mkdir()
            (src / "hello.txt").write_text("hello ubuntu 26", encoding="utf-8")
            os.symlink("hello.txt", src / "link.txt")

            # Plain round-trip
            plain_arch = base / "test.tar.zst"
            size, digest = stream_to_archive(["tar", "-C", str(src), "-cf", "-", "."], plain_arch)
            self.assertGreater(size, 0)
            self.assertEqual(digest, sha256_file(plain_arch))

            dst_plain = base / "dst_plain"
            dst_plain.mkdir()
            stream_from_archive(plain_arch, ["tar", "-C", str(dst_plain), "-xf", "-"])
            self.assertEqual((dst_plain / "hello.txt").read_text(encoding="utf-8"), "hello ubuntu 26")
            self.assertTrue((dst_plain / "link.txt").is_symlink())

            # Encrypted round-trip
            enc_arch = base / "test.tar.zst.enc"
            enc_size, enc_digest = stream_to_archive(
                ["tar", "-C", str(src), "-cf", "-", "."],
                enc_arch,
                passphrase="my-test-password",
            )
            self.assertGreater(enc_size, 0)
            self.assertEqual(enc_digest, sha256_file(enc_arch))

            # Wrong passphrase must fail
            dst_fail = base / "dst_fail"
            dst_fail.mkdir()
            with self.assertRaises(Exception):
                stream_from_archive(
                    enc_arch,
                    ["tar", "-C", str(dst_fail), "-xf", "-"],
                    passphrase="wrong-password",
                )

            # Correct passphrase succeeds
            dst_enc = base / "dst_enc"
            dst_enc.mkdir()
            stream_from_archive(
                enc_arch,
                ["tar", "-C", str(dst_enc), "-xf", "-"],
                passphrase="my-test-password",
            )
            self.assertEqual((dst_enc / "hello.txt").read_text(encoding="utf-8"), "hello ubuntu 26")
            self.assertTrue((dst_enc / "link.txt").is_symlink())


if __name__ == "__main__":
    unittest.main()
