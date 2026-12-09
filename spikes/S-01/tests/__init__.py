"""Deterministic stdlib-only unittest suite for Spike S-01."""

from pathlib import Path
import sys


sys.path.insert(0, str(Path(__file__).resolve().parents[3] / "src"))
