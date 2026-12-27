"""scripts/ci.sh --quick in a tiny fake repo with a stubbed uv: it must not pass by skipping work."""
import os
import shutil
import subprocess
import sys
from pathlib import Path

import pytest

REPO = Path(__file__).resolve().parents[1]

pytestmark = pytest.mark.skipif(sys.version_info[:2] != (3, 12), reason="ci.sh insists on Python 3.12")

# "Installs" by copying requirements-dev.txt into the venv; the line `bad` can't be installed.
UV_STUB = f"""#!/usr/bin/env bash
venv=.ci/venv
case "$1 $2" in
  "venv "*)
    mkdir -p $venv/bin
    printf '#!/bin/sh\\nexec "{sys.executable}" "$@"\\n' > $venv/bin/python
    printf '#!/bin/sh\\n' > $venv/bin/ruff
    chmod +x $venv/bin/* ;;
  "pip install") ! grep -qx bad requirements-dev.txt && cat requirements-dev.txt >> $venv/installed ;;
esac
"""


@pytest.fixture()
def repo(tmp_path):
    root = tmp_path / "repo"
    for path, text in {
        "bin/uv": UV_STUB,
        ".github/scripts/check-config.sh": "#!/bin/sh\n",
        "requirements-dev.txt": "one\ntwo\n",
        # One per group, so no group is empty.
        **{f"tests/test_a{n}.py": "def test_a():\n    pass\n" for n in range(4)},
        ".gitignore": "/.ci/\n",
    }.items():
        (root / path).parent.mkdir(parents=True, exist_ok=True)
        (root / path).write_text(text)
        (root / path).chmod(0o755)
    (root / "scripts").mkdir()
    shutil.copy(REPO / "scripts/ci.sh", root / "scripts/ci.sh")
    git = ["git", "-c", "user.name=t", "-c", "user.email=t@example.com"]
    for args in (["init", "-q"], ["add", "-A"], ["commit", "-q", "-m", "x"]):
        subprocess.run([*git, *args], cwd=root, check=True)
    return root


def ci(repo):
    env = {k: v for k, v in os.environ.items() if not k.startswith("PYTEST_")}
    env["PATH"] = f"{repo / 'bin'}:{env['PATH']}"
    return subprocess.run(
        ["scripts/ci.sh", "--quick"], cwd=repo, env=env, capture_output=True, text=True, timeout=120
    )


def test_passes_on_a_good_repo(repo):
    result = ci(repo)
    assert result.returncode == 0, result.stdout + result.stderr
    assert result.stdout.count("1 passed") == 4


def test_failed_install_fails_even_with_an_old_venv(repo):
    assert ci(repo).returncode == 0
    (repo / "requirements-dev.txt").write_text("one\nbad\n")
    result = ci(repo)
    assert result.returncode == 1
    assert "FAIL  install" in result.stdout


def test_removed_requirement_does_not_stay_installed(repo):
    ci(repo)
    (repo / "requirements-dev.txt").write_text("one\n")
    ci(repo)
    assert (repo / ".ci/venv/installed").read_text() == "one\n"


@pytest.mark.parametrize("path", ["tests/sub/test_b.py", "tests/b_test.py"])
def test_every_file_pytest_collects_is_run(repo, path):
    (repo / path).parent.mkdir(exist_ok=True)
    (repo / path).write_text("def test_b():\n    assert False\n")
    result = ci(repo)
    assert result.returncode == 1
    assert "1 failed" in result.stdout


def test_fewer_files_than_groups_run_once(repo):
    for n in range(1, 4):
        (repo / f"tests/test_a{n}.py").unlink()
    assert ci(repo).stdout.count("1 passed") == 1


def test_file_that_cannot_be_imported_fails(repo):
    (repo / "tests/test_broken.py").write_text("import no_such_module\n")
    assert ci(repo).returncode == 1
