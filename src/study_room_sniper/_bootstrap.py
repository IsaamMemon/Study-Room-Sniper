"""Select a compatible local environment for source-checkout commands."""

from importlib.machinery import PathFinder
from importlib.util import find_spec
from pathlib import Path
import site
import sys
import sysconfig


def _matches_python(venv_dir: Path) -> bool:
    try:
        config = (venv_dir / "pyvenv.cfg").read_text(encoding="utf-8")
    except (OSError, UnicodeError):
        return False

    version = [str(part) for part in sys.version_info[:2]]
    for line in config.splitlines():
        key, separator, value = line.partition("=")
        if separator and key.strip().lower() in {"version", "version_info"}:
            return value.strip().split(".")[:2] == version
    return False


def attach_local_venv(project_root: Path) -> None:
    """Make missing checkout dependencies available from a matching local venv."""
    dependencies = ("flask", "tzdata") if sys.platform == "win32" else ("flask",)
    missing = [name for name in dependencies if find_spec(name) is None]
    if not missing:
        return

    for name in (".venv", "venv"):
        venv_dir = project_root / name
        if not _matches_python(venv_dir):
            continue
        site_dir = sysconfig.get_path(
            "purelib", "venv", vars={"base": str(venv_dir), "platbase": str(venv_dir)}
        )
        if all(PathFinder.find_spec(dependency, [site_dir]) is not None for dependency in missing):
            site.addsitedir(site_dir)
            return

    raise ModuleNotFoundError(
        f"Missing application dependencies: {', '.join(missing)}. "
        "Follow One-Time Environment Setup in README.md."
    )
