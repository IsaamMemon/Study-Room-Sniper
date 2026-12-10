"""Application integration tests."""

from pathlib import Path
import sys

_REPO_ROOT = Path(__file__).resolve().parents[1]
_SRC_DIR = _REPO_ROOT / "src"
if str(_SRC_DIR) not in sys.path:
    sys.path.insert(0, str(_SRC_DIR))


from study_room_sniper._bootstrap import attach_local_venv


attach_local_venv(_REPO_ROOT)
