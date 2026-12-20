"""Helper to locate and invoke the allowlisted privileged script via pkexec."""

from __future__ import annotations

import os
import shutil
import subprocess
from pathlib import Path
from typing import Optional

INSTALLED_HELPER = Path("/usr/libexec/ubuntu-data-mover-privileged")


def get_privileged_helper_path() -> Optional[Path]:
    """Return path to ubuntu-data-mover-privileged (installed or repo copy)."""
    if INSTALLED_HELPER.is_file() and os.access(INSTALLED_HELPER, os.X_OK):
        return INSTALLED_HELPER

    # Repo / portable bundle layout: <root>/src/ubuntu_data_mover/core/privileged.py
    repo_root = Path(__file__).resolve().parents[3]
    local_helper = repo_root / "bin" / "ubuntu-data-mover-privileged"
    if local_helper.is_file() and os.access(local_helper, os.X_OK):
        return local_helper
    return None


def build_privileged_cmd(subcommand: str, extra_args: Optional[list[str]] = None) -> list[str]:
    """Build command list using pkexec (or direct call if already running as root)."""
    helper = get_privileged_helper_path()
    if helper is None:
        raise FileNotFoundError("ubuntu-data-mover-privileged helper not found")
    args = [str(helper), subcommand, *(extra_args or [])]
    if os.geteuid() == 0:
        return args
    if not shutil.which("pkexec"):
        raise FileNotFoundError("pkexec is required for privileged backup/restore operations")
    return ["pkexec", *args]


def run_privileged_json(subcommand: str, extra_args: Optional[list[str]] = None) -> tuple[int, str, str]:
    cmd = build_privileged_cmd(subcommand, extra_args)
    proc = subprocess.run(cmd, capture_output=True, text=True, check=False)
    return proc.returncode, proc.stdout.strip(), proc.stderr.strip()
