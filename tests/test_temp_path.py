"""A temp folder path too long for Chromium stops the browser tests at once, with the reason."""
import os
import subprocess
import sys
import tempfile
from pathlib import Path
from types import SimpleNamespace

import pytest

from tests.conftest import MAX_TEMP_PATH, pytest_collection_modifyitems

BROWSER, OTHER = SimpleNamespace(fixturenames=["page"]), SimpleNamespace(fixturenames=["db"])


def test_a_long_temp_path_stops_a_run_with_browser_tests(monkeypatch):
    monkeypatch.setattr(tempfile, "tempdir", "/".ljust(MAX_TEMP_PATH + 1, "x"))
    with pytest.raises(pytest.UsageError, match="TMPDIR is too long"):
        pytest_collection_modifyitems([OTHER, BROWSER])
    pytest_collection_modifyitems([OTHER])


def test_the_longest_path_that_works_is_allowed(monkeypatch):
    monkeypatch.setattr(tempfile, "tempdir", "/".ljust(MAX_TEMP_PATH, "x"))
    pytest_collection_modifyitems([BROWSER])


@pytest.mark.parametrize("chosen, code", [("board_browser", 4), ("temp_path", 0)])
def test_only_the_tests_that_will_run_count(tmp_path, chosen, code):
    folder = str(tmp_path / "t").ljust(MAX_TEMP_PATH + 1, "x")
    os.mkdir(folder)
    result = subprocess.run(
        [sys.executable, "-m", "pytest", "--collect-only", "-q", "-p", "no:cacheprovider", "-k", chosen,
         "tests/test_board_browser.py", "tests/test_temp_path.py"],
        cwd=Path(__file__).parents[1], env={**os.environ, "TMPDIR": folder}, capture_output=True, text=True)
    assert result.returncode == code, result.stdout + result.stderr
    assert ("TMPDIR is too long" in result.stderr) == bool(code)
