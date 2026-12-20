"""Streaming compression, AES-256 encryption, and SHA-256 integrity helpers.

Zero temporary archive files are written to `/` or `/tmp`. Passphrases are always
passed via child environment variable `UDM_PASSPHRASE` (never command-line args).
"""

from __future__ import annotations

import hashlib
import os
import subprocess
import threading
from pathlib import Path
from typing import Callable, Optional

from ubuntu_data_mover import PASSPHRASE_SENTINEL_NAME, PASSPHRASE_SENTINEL_TOKEN

CHUNK_SIZE = 1024 * 1024  # 1 MiB
OPENSSL_CIPHER_ARGS = [
    "openssl",
    "enc",
    "-aes-256-cbc",
    "-pbkdf2",
    "-iter",
    "200000",
    "-salt",
    "-pass",
    "env:UDM_PASSPHRASE",
]


class PipelineCancelled(RuntimeError):
    """Raised when a streaming backup/restore pipeline is cancelled."""


class PipelineError(RuntimeError):
    """Raised when a streaming backup/restore pipeline fails."""


def sha256_file(path: Path, cancel_event: Optional[threading.Event] = None) -> str:
    hasher = hashlib.sha256()
    with path.open("rb") as fh:
        while True:
            if cancel_event is not None and cancel_event.is_set():
                raise PipelineCancelled("Checksum verification cancelled")
            chunk = fh.read(CHUNK_SIZE)
            if not chunk:
                break
            hasher.update(chunk)
    return hasher.hexdigest()


def write_passphrase_sentinel(backup_dir: Path, passphrase: str) -> Path:
    """Write a small encrypted sentinel file to verify passphrases before restoring."""
    sentinel_path = backup_dir / PASSPHRASE_SENTINEL_NAME
    env = {**os.environ, "UDM_PASSPHRASE": passphrase}
    proc = subprocess.run(
        [*OPENSSL_CIPHER_ARGS, "-out", str(sentinel_path)],
        input=PASSPHRASE_SENTINEL_TOKEN,
        env=env,
        capture_output=True,
        check=False,
    )
    if proc.returncode != 0:
        raise PipelineError(f"Failed to write passphrase sentinel: {proc.stderr.decode(errors='ignore')}")
    return sentinel_path


def verify_passphrase_sentinel(backup_dir: Path, passphrase: str) -> bool:
    """Return True if the passphrase cleanly decrypts the sentinel file."""
    sentinel_path = backup_dir / PASSPHRASE_SENTINEL_NAME
    if not sentinel_path.is_file():
        return False
    env = {**os.environ, "UDM_PASSPHRASE": passphrase}
    proc = subprocess.run(
        [*OPENSSL_CIPHER_ARGS, "-d", "-in", str(sentinel_path)],
        env=env,
        capture_output=True,
        check=False,
    )
    return proc.returncode == 0 and proc.stdout == PASSPHRASE_SENTINEL_TOKEN


def _terminate_procs(procs: list[subprocess.Popen]) -> None:
    for proc in procs:
        if proc.poll() is None:
            try:
                proc.terminate()
            except OSError:
                pass
    for proc in procs:
        if proc.poll() is None:
            try:
                proc.wait(timeout=3)
            except subprocess.TimeoutExpired:
                try:
                    proc.kill()
                except OSError:
                    pass


def stream_to_archive(
    producer_cmd: list[str],
    dest_path: Path,
    passphrase: Optional[str] = None,
    cancel_event: Optional[threading.Event] = None,
    progress_cb: Optional[Callable[[int], None]] = None,
    acceptable_producer_codes: tuple[int, ...] = (0,),
    producer_env: Optional[dict[str, str]] = None,
) -> tuple[int, str]:
    """Stream `producer_cmd | zstd -T0 -3 [| openssl enc ...]` directly to `dest_path`.

    Returns `(size_bytes, sha256_hex)`.
    """
    dest_path.parent.mkdir(parents=True, exist_ok=True)
    tmp_path = dest_path.with_name(dest_path.name + ".part")

    procs: list[subprocess.Popen] = []
    stderr_buffers: dict[str, list[bytes]] = {}

    def _drain_stderr(name: str, pipe) -> None:
        buf: list[bytes] = []
        stderr_buffers[name] = buf
        if pipe is None:
            return
        try:
            for chunk in iter(lambda: pipe.read(4096), b""):
                if len(buf) < 64:
                    buf.append(chunk)
        finally:
            pipe.close()

    threads: list[threading.Thread] = []
    try:
        p_prod = subprocess.Popen(
            producer_cmd,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            env=producer_env,
        )
        procs.append(p_prod)
        t_prod = threading.Thread(target=_drain_stderr, args=("producer", p_prod.stderr), daemon=True)
        t_prod.start()
        threads.append(t_prod)

        p_zstd = subprocess.Popen(
            ["zstd", "-q", "-T0", "-3", "-c"],
            stdin=p_prod.stdout,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
        )
        procs.append(p_zstd)
        if p_prod.stdout is not None:
            p_prod.stdout.close()
        t_zstd = threading.Thread(target=_drain_stderr, args=("zstd", p_zstd.stderr), daemon=True)
        t_zstd.start()
        threads.append(t_zstd)

        final_proc = p_zstd
        if passphrase:
            enc_env = {**os.environ, "UDM_PASSPHRASE": passphrase}
            p_enc = subprocess.Popen(
                OPENSSL_CIPHER_ARGS,
                stdin=p_zstd.stdout,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                env=enc_env,
            )
            procs.append(p_enc)
            if p_zstd.stdout is not None:
                p_zstd.stdout.close()
            t_enc = threading.Thread(target=_drain_stderr, args=("openssl", p_enc.stderr), daemon=True)
            t_enc.start()
            threads.append(t_enc)
            final_proc = p_enc

        hasher = hashlib.sha256()
        total_written = 0
        assert final_proc.stdout is not None
        with tmp_path.open("wb") as out_fh:
            while True:
                if cancel_event is not None and cancel_event.is_set():
                    _terminate_procs(procs)
                    raise PipelineCancelled("Backup cancelled by user")
                chunk = final_proc.stdout.read(CHUNK_SIZE)
                if not chunk:
                    break
                out_fh.write(chunk)
                hasher.update(chunk)
                total_written += len(chunk)
                if progress_cb is not None:
                    progress_cb(total_written)

        final_proc.stdout.close()
        for proc in procs:
            proc.wait()
        for th in threads:
            th.join(timeout=2)

        if p_prod.returncode not in acceptable_producer_codes:
            err = b"".join(stderr_buffers.get("producer", [])).decode(errors="ignore").strip()
            raise PipelineError(f"Producer failed (exit {p_prod.returncode}): {err}")
        if p_zstd.returncode != 0:
            err = b"".join(stderr_buffers.get("zstd", [])).decode(errors="ignore").strip()
            raise PipelineError(f"zstd compression failed (exit {p_zstd.returncode}): {err}")
        if passphrase and procs[-1].returncode != 0:
            err = b"".join(stderr_buffers.get("openssl", [])).decode(errors="ignore").strip()
            raise PipelineError(f"openssl encryption failed (exit {procs[-1].returncode}): {err}")

        os.replace(tmp_path, dest_path)
        return total_written, hasher.hexdigest()
    except Exception:
        _terminate_procs(procs)
        if tmp_path.exists():
            try:
                tmp_path.unlink()
            except OSError:
                pass
        raise


def stream_from_archive(
    src_path: Path,
    consumer_cmd: list[str],
    passphrase: Optional[str] = None,
    cancel_event: Optional[threading.Event] = None,
    progress_cb: Optional[Callable[[int], None]] = None,
    consumer_env: Optional[dict[str, str]] = None,
) -> str:
    """Stream `src_path` through `[openssl enc -d |] zstd -d | consumer_cmd`.

    Returns stderr output from consumer (trimmed) for warning reporting.
    """
    if not src_path.is_file():
        raise PipelineError(f"Archive not found: {src_path}")

    procs: list[subprocess.Popen] = []
    stderr_buffers: dict[str, list[bytes]] = {}

    def _drain_stderr(name: str, pipe) -> None:
        buf: list[bytes] = []
        stderr_buffers[name] = buf
        if pipe is None:
            return
        try:
            for chunk in iter(lambda: pipe.read(4096), b""):
                if len(buf) < 64:
                    buf.append(chunk)
        finally:
            pipe.close()

    threads: list[threading.Thread] = []
    try:
        first_proc: subprocess.Popen
        if passphrase:
            dec_env = {**os.environ, "UDM_PASSPHRASE": passphrase}
            p_dec = subprocess.Popen(
                [*OPENSSL_CIPHER_ARGS, "-d"],
                stdin=subprocess.PIPE,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                env=dec_env,
            )
            procs.append(p_dec)
            t_dec = threading.Thread(target=_drain_stderr, args=("openssl", p_dec.stderr), daemon=True)
            t_dec.start()
            threads.append(t_dec)
            first_proc = p_dec

            p_zstd = subprocess.Popen(
                ["zstd", "-q", "-d", "-c"],
                stdin=p_dec.stdout,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
            )
            procs.append(p_zstd)
            if p_dec.stdout is not None:
                p_dec.stdout.close()
        else:
            p_zstd = subprocess.Popen(
                ["zstd", "-q", "-d", "-c"],
                stdin=subprocess.PIPE,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
            )
            procs.append(p_zstd)
            first_proc = p_zstd

        t_zstd = threading.Thread(target=_drain_stderr, args=("zstd", p_zstd.stderr), daemon=True)
        t_zstd.start()
        threads.append(t_zstd)

        p_cons = subprocess.Popen(
            consumer_cmd,
            stdin=p_zstd.stdout,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.PIPE,
            env=consumer_env,
        )
        procs.append(p_cons)
        if p_zstd.stdout is not None:
            p_zstd.stdout.close()
        t_cons = threading.Thread(target=_drain_stderr, args=("consumer", p_cons.stderr), daemon=True)
        t_cons.start()
        threads.append(t_cons)

        total_read = 0
        assert first_proc.stdin is not None
        try:
            with src_path.open("rb") as in_fh:
                while True:
                    if cancel_event is not None and cancel_event.is_set():
                        _terminate_procs(procs)
                        raise PipelineCancelled("Restore cancelled by user")
                    chunk = in_fh.read(CHUNK_SIZE)
                    if not chunk:
                        break
                    first_proc.stdin.write(chunk)
                    total_read += len(chunk)
                    if progress_cb is not None:
                        progress_cb(total_read)
        except BrokenPipeError:
            pass
        finally:
            try:
                first_proc.stdin.close()
            except OSError:
                pass

        for proc in procs:
            proc.wait()
        for th in threads:
            th.join(timeout=2)

        if passphrase and procs[0].returncode != 0:
            err = b"".join(stderr_buffers.get("openssl", [])).decode(errors="ignore").strip()
            raise PipelineError(f"Decryption failed (wrong passphrase or corrupted file): {err}")
        if p_zstd.returncode != 0:
            err = b"".join(stderr_buffers.get("zstd", [])).decode(errors="ignore").strip()
            raise PipelineError(f"zstd decompression failed (exit {p_zstd.returncode}): {err}")
        if p_cons.returncode != 0:
            err = b"".join(stderr_buffers.get("consumer", [])).decode(errors="ignore").strip()
            raise PipelineError(f"Restore consumer failed (exit {p_cons.returncode}): {err}")

        return b"".join(stderr_buffers.get("consumer", [])).decode(errors="ignore").strip()
    except Exception:
        _terminate_procs(procs)
        raise
