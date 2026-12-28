"""scripts/release.sh with a stubbed docker: which tags it pushes, and when it refuses."""
import os
import shutil
import subprocess
from pathlib import Path

import pytest

REPO = Path(__file__).resolve().parents[1]
GIT = ["git", "-c", "user.name=t", "-c", "user.email=t@example.com"]


@pytest.fixture()
def repo(tmp_path):
    origin, root = tmp_path / "origin.git", tmp_path / "repo"
    (root / "scripts").mkdir(parents=True)
    shutil.copy(REPO / "scripts/release.sh", root / "scripts/release.sh")
    (tmp_path / "bin").mkdir()
    (tmp_path / "bin/docker").write_text('#!/bin/sh\necho "$*" >> "$DOCKER_LOG"\n')
    (tmp_path / "bin/docker").chmod(0o755)
    subprocess.run(["git", "init", "-q", "--bare", str(origin)], check=True)
    for args in (["init", "-q"], ["add", "-A"], ["commit", "-q", "-m", "x"], ["remote", "add", "origin", str(origin)]):
        subprocess.run([*GIT, *args], cwd=root, check=True)
    return root


def tag(repo, name, push=True):
    subprocess.run([*GIT, "tag", "-a", name, "-m", name], cwd=repo, check=True)
    if push:
        subprocess.run([*GIT, "push", "-q", "origin", name], cwd=repo, check=True)


def release(repo, *args):
    env = dict(os.environ, PATH=f"{repo.parent / 'bin'}:{os.environ['PATH']}", HOME=str(repo.parent),
               DOCKER_LOG=str(repo.parent / "docker.log"), TMPDIR=str(repo.parent))
    env.pop("RELEASE_IMAGE", None)
    return subprocess.run(["scripts/release.sh", *args], cwd=repo, env=env, capture_output=True, text=True, timeout=60)


def build_line(repo):
    log = (repo.parent / "docker.log").read_text().splitlines()
    return next(line for line in log if line.startswith("buildx build"))


@pytest.mark.parametrize(
    "name, latest", [("v2.0.0", True), ("v1.0.0", False), ("v3.0.0-rc.1", False)]
)
def test_latest_moves_only_for_the_newest_stable_version(repo, name, latest):
    for existing in ("v1.0.0", "v2.0.0", "v3.0.0-rc.1"):
        tag(repo, existing)
    result = release(repo, name, "--dry-run")
    assert result.returncode == 0, result.stdout + result.stderr
    line = build_line(repo)
    assert f"ghcr.io/sevasek/agent-crm:{name}" in line
    assert ("agent-crm:latest" in line) == latest
    assert "--push" not in line


def test_refuses_a_tag_that_is_not_on_origin(repo):
    tag(repo, "v1.0.0", push=False)
    result = release(repo, "v1.0.0")
    assert result.returncode == 1
    assert "is not on origin" in result.stderr
    assert not (repo.parent / "docker.log").exists()


def test_refuses_to_push_without_a_login(repo):
    tag(repo, "v1.0.0")
    result = release(repo, "v1.0.0")
    assert result.returncode == 1
    assert "ghcr.env not found" in result.stderr
