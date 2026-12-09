from __future__ import annotations

import importlib.util
from pathlib import Path
import site
import sys

_REPO_ROOT = Path(__file__).resolve().parent
_SRC_DIR = _REPO_ROOT / "src"
if str(_SRC_DIR) not in sys.path:
    sys.path.insert(0, str(_SRC_DIR))


def _bootstrap_local_venv() -> None:
    if importlib.util.find_spec("flask") is not None and (
        sys.platform != "win32" or importlib.util.find_spec("tzdata") is not None
    ):
        return
    ver = f"{sys.version_info.major}.{sys.version_info.minor}"
    for venv_name in (".venv", "venv"):
        venv_dir = _REPO_ROOT / venv_name
        for site_dir in (
            venv_dir / "Lib" / "site-packages",
            venv_dir / "lib" / f"python{ver}" / "site-packages",
        ):
            if site_dir.is_dir():
                site.addsitedir(str(site_dir))
                if importlib.util.find_spec("flask") is not None:
                    return


_bootstrap_local_venv()

from study_room_sniper import create_app


app = create_app()


if __name__ == "__main__":
    app.run(debug=app.config["DEBUG"])
