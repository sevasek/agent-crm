"""scripts/ci.sh in a tiny fake repo with stubbed tools: it must not pass by skipping work."""
import os
import shutil
import subprocess
import sys
import tempfile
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
    printf '#!/bin/sh\\n' | tee $venv/bin/ruff > $venv/bin/pip-audit
    chmod +x $venv/bin/* ;;
  "pip install") ! grep -qx bad requirements-dev.txt && cat requirements-dev.txt >> $venv/installed ;;
esac
"""


@pytest.fixture()
def repo(tmp_path):
    root = tmp_path / "repo"
    for path, text in {
        "bin/uv": UV_STUB,
        "bin/npm": "#!/bin/sh\n",
        "bin/docker": '#!/bin/sh\necho "$*" >> "$DOCKER_LOG"\ncase "$*" in *--severity*) cat "$DOCKER_LOG.trivy" 2>/dev/null; [ ! -e "$DOCKER_LOG.fail" ];; esac\n',
        **{
            f".github/scripts/{name}.sh": "#!/bin/sh\n"
            for name in ("check-config", "scan-secrets", "check-image-hygiene", "check-entrypoint-restart")
        },
        "docs/WELCOME.md": "hello\n",
        "requirements-dev.txt": "one\ntwo\n",
        # One per group, so no group is empty.
        **{f"tests/test_a{n}.py": "def test_a():\n    pass\n" for n in range(4)},
        ".gitignore": "/.ci/\ndata/\n__pycache__/\n",
    }.items():
        (root / path).parent.mkdir(parents=True, exist_ok=True)
        (root / path).write_text(text)
        (root / path).chmod(0o755)
    (root / "scripts").mkdir()
    shutil.copy(REPO / "scripts/ci.sh", root / "scripts/ci.sh")
    subprocess.run(["git", "init", "-q"], cwd=root, check=True)
    commit(root)
    return root


def commit(repo):
    git = ["git", "-c", "user.name=t", "-c", "user.email=t@example.com"]
    subprocess.run([*git, "add", "-A"], cwd=repo, check=True)
    subprocess.run([*git, "commit", "-q", "-m", "x"], cwd=repo, check=True)


def ci(repo, *args, tmpdir=None, prefix=()):
    env = {k: v for k, v in os.environ.items() if not k.startswith("PYTEST_")}
    env["PATH"] = f"{repo / 'bin'}:{env['PATH']}"
    env["DOCKER_LOG"] = str(repo.parent / "docker.log")
    env["TMPDIR"] = str(tmpdir or repo.parent)
    env.pop("CI", None)
    return subprocess.run(
        [*prefix, "scripts/ci.sh", *(args or ["--quick"])], cwd=repo, env=env, capture_output=True, text=True, timeout=120
    )


def test_passes_on_a_good_repo(repo):
    result = ci(repo)
    assert result.returncode == 0, result.stdout + result.stderr
    assert result.stdout.count("1 passed") == 4


def record_network(repo):
    """Make one of the fake repo's tests write down which network it ran in."""
    seen = repo.parent / "netns"
    (repo / "tests/test_a0.py").write_text(
        "import os\n\ndef test_a():\n"
        f"    open({str(seen)!r}, 'w').write(os.readlink('/proc/self/ns/net'))\n")
    return seen


def can_create_namespaces():
    """Asked here rather than of ci.sh, so that a broken probe there fails the test."""
    try:
        return subprocess.run(
            ["unshare", "--map-root-user", "--net", "ip", "link", "set", "lo", "up"], capture_output=True
        ).returncode == 0
    except FileNotFoundError:
        return False


def test_tests_run_in_their_own_network(repo):
    """Or a container starting elsewhere breaks the browser tests (issue 344)."""
    if not can_create_namespaces():
        pytest.skip("this system does not allow a private network namespace")
    seen = record_network(repo)
    result = ci(repo)
    assert result.returncode == 0, result.stdout + result.stderr
    assert "NOTE  no private network" not in result.stdout
    assert seen.read_text() != os.readlink("/proc/self/ns/net")


def test_without_namespaces_the_tests_still_run_and_the_summary_says_so(repo):
    (repo / "bin/unshare").write_text("#!/bin/sh\nexit 1\n")
    (repo / "bin/unshare").chmod(0o755)
    seen = record_network(repo)
    result = ci(repo)
    assert result.returncode == 0, result.stdout + result.stderr
    assert seen.read_text() == os.readlink("/proc/self/ns/net")
    summary = result.stdout[result.stdout.index("PASS  install"):]
    assert "NOTE  no private network" in summary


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


def test_one_files_tests_are_spread_over_the_groups_and_each_runs_once(repo):
    ran = repo.parent / "ran"
    (repo / "tests/test_big.py").write_text(
        "import pytest\n\n"
        "@pytest.mark.parametrize('x', ['a b', 'a::b', 'a\\nb', '[a]', '$a', '*', 'é', ''])\n"
        f"def test_big(x):\n    open({str(ran)!r}, 'a').write(ascii(x) + '\\n')\n")
    result = ci(repo)
    assert result.returncode == 0, result.stdout + result.stderr
    assert result.stdout.count("3 passed") == 4
    assert sorted(ran.read_text().splitlines()) == sorted(
        map(ascii, ["a b", "a::b", "a\nb", "[a]", "$a", "*", "é", ""]))


def test_fewer_files_than_groups_run_once(repo):
    for n in range(1, 4):
        (repo / f"tests/test_a{n}.py").unlink()
    assert ci(repo).stdout.count("1 passed") == 1


def test_a_test_whose_id_cannot_be_read_fails(repo):
    (repo / "tests/test_a:b.py").write_text("def test_b():\n    pass\n")
    result = ci(repo)
    assert result.returncode == 1
    assert "pytest collected 5 tests, but 4 test IDs could be read" in result.stdout


def test_file_that_cannot_be_imported_fails(repo):
    (repo / "tests/test_broken.py").write_text("import no_such_module\n")
    assert ci(repo).returncode == 1


NEEDS_REGIONS = "from pathlib import Path\n\n\ndef test_regions():\n    assert Path('app/data/regions.json').read_text()\n"


def full(repo, **kwargs):
    # No arguments means the full run; ci() defaults to --quick.
    return ci(repo, "", **kwargs)


def test_full_run_fails_when_a_needed_file_is_ignored_and_uncommitted(repo):
    (repo / "app/data").mkdir(parents=True)
    (repo / "app/data/regions.json").write_text("{}")
    (repo / "tests/test_regions.py").write_text(NEEDS_REGIONS)
    commit(repo)
    result = full(repo)
    assert result.returncode == 1, result.stdout
    assert "FileNotFoundError" in result.stdout


def test_full_run_passes_and_tests_can_use_git(repo):
    head = subprocess.run(["git", "rev-parse", "HEAD"], cwd=repo, capture_output=True, text=True).stdout.strip()
    (repo / "tests/test_git.py").write_text(
        "import subprocess\n\n\ndef test_git():\n"
        f"    subprocess.run(['git', 'cat-file', '-e', '{head}'], check=True)\n"
        "    assert not subprocess.check_output(['git', 'status', '--porcelain'])\n"
    )
    commit(repo)
    result = full(repo)
    assert result.returncode == 0, result.stdout + result.stderr


def test_only_the_full_run_makes_missing_chromium_a_failure(repo):
    (repo / "tests/test_a0.py").write_text("import os\n\n\ndef test_a():\n    assert os.getenv('CI')\n")
    commit(repo)

    assert ci(repo, "--quick").returncode == 1
    result = ci(repo, "")

    assert result.returncode == 0, result.stdout + result.stderr


def test_leftovers_of_a_killed_run_are_removed_and_nothing_else(repo, tmp_path):
    scratch = tmp_path / "scratch"
    mine, other = scratch / "agent-crm-ci.killed", scratch / "agent-crm-ci.other"
    for path in (mine, other):
        path.mkdir(parents=True)
    (repo / ".ci").mkdir()
    (repo / ".ci/work-dir").write_text(f"{mine}\n")
    assert ci(repo, tmpdir=scratch).returncode == 0
    assert [p.name for p in scratch.iterdir()] == [other.name]


def record_database_folder(repo):
    """Make one of the fake repo's tests write down where its files and database go."""
    seen = repo.parent / "folder"
    (repo / "tests/test_a0.py").write_text(
        "import os\n\ndef test_a(tmp_path):\n"
        f"    open({str(seen)!r}, 'w').write(f\"{{tmp_path}}\\n{{os.environ['DATABASE_URL'][10:]}}\")\n")
    return seen


def test_databases_are_in_ram_and_a_killed_runs_folder_is_removed(repo):
    seen = record_database_folder(repo)
    result = ci(repo)
    assert result.returncode == 0, result.stdout + result.stderr
    if "NOTE  test databases are on disk" in result.stdout:
        pytest.skip("this system has no /dev/shm with enough free memory")
    files, db = map(Path, seen.read_text().split("\n"))
    ram = db.parent
    assert ram.parent == Path("/dev/shm") and ram in files.parents
    assert not ram.exists()

    ram.mkdir()
    (ram / "from-a-killed-run").touch()
    # Report enough memory, however much other programs took since the first run.
    for name, text in {"df": "echo 9999", "awk": "exit 0"}.items():
        (repo / "bin" / name).write_text(f"#!/bin/sh\n{text}\n")
        (repo / "bin" / name).chmod(0o755)
    result = ci(repo)
    assert "NOTE  test databases are on disk" not in result.stdout
    assert not ram.exists()


def test_without_ram_the_databases_are_on_disk_and_the_run_says_so(repo):
    (repo / "bin/df").write_text("#!/bin/sh\nexit 1\n")
    (repo / "bin/df").chmod(0o755)
    seen = record_database_folder(repo)
    result = ci(repo)
    assert result.returncode == 0, result.stdout + result.stderr
    assert result.stdout.count("NOTE  test databases are on disk") == 1
    files, db = map(Path, seen.read_text().split("\n"))
    assert db.parent.parent == repo.parent and db.parent in files.parents


def test_a_dev_shm_that_cannot_run_scripts_is_not_used(repo):
    prefix = ["unshare", "--map-root-user", "--mount", "bash", "-c",
              'mount -t tmpfs -o noexec tmpfs /dev/shm && "$@" && ls -A /dev/shm', "noexec"]
    if subprocess.run([*prefix, "true"], capture_output=True).returncode != 0:
        pytest.skip("this system does not allow a private mount namespace")
    (repo / "tests/test_a0.py").write_text(
        "import subprocess\n\ndef test_a(tmp_path):\n    stub = tmp_path / 'stub'\n"
        "    stub.write_text('#!/bin/sh\\n')\n    stub.chmod(0o755)\n"
        "    subprocess.run([stub], check=True)\n")
    # In a real run tmp_path is itself in /dev/shm, which the mount hides.
    with tempfile.TemporaryDirectory() as folder:
        result = ci(shutil.copytree(repo, Path(folder) / "repo"), prefix=prefix)
    assert result.returncode == 0, result.stdout + result.stderr
    assert result.stdout.count("NOTE  test databases are on disk") == 1
    assert result.stdout.splitlines()[-1].startswith("CI PASSED"), "a folder was left in /dev/shm"


def change(repo, path):
    """Commit a change to `path` on a branch that left origin/main."""
    subprocess.run(["git", "update-ref", "refs/remotes/origin/main", "HEAD"], cwd=repo, check=True)
    (repo / path).parent.mkdir(parents=True, exist_ok=True)
    with (repo / path).open("a") as f:
        f.write("\n")
    commit(repo)


@pytest.mark.parametrize(
    "path, skipped",
    [
        ("README.md", "tests docs image"),
        ("docs/DEPLOY.md", "tests image"),
        ("docs/CLI.md", "image"),
        ("app/main.py", "docs"),
        ("tests/test_a0.py", "docs image"),
        ("app/static/style.css", ""),
        ("requirements.txt", "docs"),
        ("something-new", "docs"),
        ("scripts/ci.sh", ""),
    ],
)
def test_only_the_checks_a_change_can_affect_run(repo, path, skipped):
    change(repo, path)
    result = full(repo)
    assert result.returncode == 0, result.stdout + result.stderr
    assert [line.split()[1] for line in result.stdout.splitlines() if line.startswith("SKIP")] == skipped.split()
    assert ("tests-0" in result.stdout) == ("tests" not in skipped)


def test_nothing_differing_from_main_runs_everything(repo):
    subprocess.run(["git", "update-ref", "refs/remotes/origin/main", "HEAD"], cwd=repo, check=True)
    result = full(repo)
    assert result.returncode == 0, result.stdout + result.stderr
    assert "SKIP" not in result.stdout


def test_a_rename_out_of_the_app_still_builds_the_image(repo):
    change(repo, "scripts/create_admin.py")
    subprocess.run(["git", "update-ref", "refs/remotes/origin/main", "HEAD"], cwd=repo, check=True)
    (repo / "docs/moved.py").write_text((repo / "scripts/create_admin.py").read_text())
    (repo / "scripts/create_admin.py").unlink()
    commit(repo)
    result = full(repo)
    assert "SKIP  image" not in result.stdout, result.stdout


def test_all_skips_nothing(repo):
    change(repo, "README.md")
    result = ci(repo, "--all")
    assert result.returncode == 0, result.stdout + result.stderr
    assert "SKIP" not in result.stdout
    assert "CI PASSED  FULL" in result.stdout


def test_trivy_findings_are_reported_without_failing(repo):
    (repo.parent / "docker.log.trivy").write_text("Total: 2 (HIGH: 2, CRITICAL: 0)\n")
    result = full(repo)
    assert result.returncode == 0, result.stdout + result.stderr
    assert "NOTE  trivy found" in result.stdout


def test_a_scan_that_cannot_run_fails(repo):
    (repo.parent / "docker.log.fail").touch()
    result = full(repo)
    assert result.returncode == 1
    assert "FAIL  image" in result.stdout


def test_secrets_scan_refuses_a_shallow_checkout(tmp_path):
    source, shallow = tmp_path / "source", tmp_path / "shallow"
    script = source / ".github/scripts/scan-secrets.sh"
    script.parent.mkdir(parents=True)
    shutil.copy(REPO / ".github/scripts/scan-secrets.sh", script)
    git = ["git", "-c", "user.name=t", "-c", "user.email=t@example.com", "-C", str(source)]
    subprocess.run([*git, "init", "-q"], check=True)
    subprocess.run([*git, "add", "-A"], check=True)
    for message in ("one", "two"):
        subprocess.run([*git, "commit", "-q", "--allow-empty", "-m", message], check=True)
    subprocess.run(["git", "clone", "-q", "--depth", "1", source.as_uri(), str(shallow)], check=True)

    done = subprocess.run(["bash", str(shallow / ".github/scripts/scan-secrets.sh")], capture_output=True, text=True)

    assert done.returncode == 1
    assert "git fetch --unshallow" in done.stderr
