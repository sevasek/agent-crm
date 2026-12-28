"""A temp folder path too long for Chromium stops the browser tests at once, with the reason."""
import tempfile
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
