"""Application integration tests and local virtual-environment path bootstrap."""

from __future__ import annotations

import importlib.util
from pathlib import Path
import site
import sys

_REPO_ROOT = Path(__file__).resolve().parents[1]
_SRC_DIR = _REPO_ROOT / "src"
if str(_SRC_DIR) not in sys.path:
    sys.path.insert(0, str(_SRC_DIR))


def _bootstrap_local_venv() -> None:
    """Attach repo-local .venv/venv site-packages when running with an unactivated interpreter."""
    if importlib.util.find_spec("flask") is not None and (
        sys.platform != "win32" or importlib.util.find_spec("tzdata") is not None
    ):
        return

    ver = f"{sys.version_info.major}.{sys.version_info.minor}"
    for venv_name in (".venv", "venv"):
        venv_dir = _REPO_ROOT / venv_name
        cfg = venv_dir / "pyvenv.cfg"
        if cfg.is_file():
            try:
                cfg_text = cfg.read_text(encoding="utf-8", errors="ignore")
            except OSError:
                cfg_text = ""
            version_lines = [
                line.split("=", 1)[1].strip()
                for line in cfg_text.splitlines()
                if line.strip().lower().startswith("version") and "=" in line
            ]
            if version_lines and not version_lines[0].startswith(f"{ver}."):
                continue

        candidates = (
            venv_dir / "Lib" / "site-packages",
            venv_dir / "lib" / f"python{ver}" / "site-packages",
        )
        for site_dir in candidates:
            if site_dir.is_dir():
                site.addsitedir(str(site_dir))
                if importlib.util.find_spec("flask") is not None:
                    return


_bootstrap_local_venv()

if importlib.util.find_spec("flask") is None:
    raise RuntimeError(
        "Missing required dependencies from requirements.txt (Flask / tzdata).\n"
        "Run one-time setup from the repository root first:\n"
        "  Windows (PowerShell):  python -m venv .venv ; .\\.venv\\Scripts\\python -m pip install -r requirements.txt\n"
        "  macOS / Linux:         python3 -m venv .venv && .venv/bin/python -m pip install -r requirements.txt"
    )
