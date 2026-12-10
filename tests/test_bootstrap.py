"""Regression checks for checkout virtual environment selection."""

from pathlib import Path
import sys
import sysconfig
from tempfile import TemporaryDirectory
from unittest import TestCase, skipUnless
from unittest.mock import patch

from study_room_sniper._bootstrap import attach_local_venv


class BootstrapTests(TestCase):
    def setUp(self) -> None:
        self.project_root = Path(self.enterContext(TemporaryDirectory()))
        self.version = ".".join(str(part) for part in sys.version_info[:3])

    def make_venv(self, name: str, version: str, *dependencies: str) -> str:
        venv_dir = self.project_root / name
        site_dir = Path(sysconfig.get_path(
            "purelib", "venv", vars={"base": str(venv_dir), "platbase": str(venv_dir)}
        ))
        site_dir.mkdir(parents=True)
        (venv_dir / "pyvenv.cfg").write_text(f"version = {version}\n", encoding="utf-8")
        for dependency in dependencies:
            (site_dir / f"{dependency}.py").touch()
        return str(site_dir)

    def test_skips_venv_created_by_a_different_python_version(self) -> None:
        self.make_venv(".venv", "2.7.18", "flask", "tzdata")
        expected = self.make_venv("venv", self.version, "flask", "tzdata")

        with patch("study_room_sniper._bootstrap.find_spec", return_value=None), patch.object(sys, "path", []):
            attach_local_venv(self.project_root)
            self.assertEqual(sys.path, [expected])

    @skipUnless(sys.platform == "win32", "Windows requires packaged timezone data")
    def test_skips_venv_that_has_flask_but_is_missing_tzdata(self) -> None:
        self.make_venv(".venv", self.version, "flask")
        expected = self.make_venv("venv", self.version, "flask", "tzdata")

        with patch("study_room_sniper._bootstrap.find_spec", return_value=None), patch.object(sys, "path", []):
            attach_local_venv(self.project_root)
            self.assertEqual(sys.path, [expected])
