"""scripts/cd.sh against a local fake server: real git repos, stubbed ssh and docker."""
import os
import shutil
import subprocess
from pathlib import Path

import pytest

REPO = Path(__file__).resolve().parents[1]

SSH_STUB = """#!/usr/bin/env bash
while [[ $1 == -o ]]; do shift 2; done
shift
exec bash -c "$*"
"""

# Logs every call, and fails the subcommand named in $FAKE/fail (or, once the
# stack has been stopped, in $FAKE/fail-after-stop).
DOCKER_STUB = """#!/usr/bin/env bash
echo "$*" >> "$FAKE/docker.log"
fail=$(cat "$FAKE/fail" 2>/dev/null)
[[ "$*" != *" stop" || ! -e "$FAKE/fail-after-stop" ]] || mv "$FAKE/fail-after-stop" "$FAKE/fail"
[[ -z $fail || "$*" != *"$fail"* ]] || exit 1
case "$*" in
  *user_version*) cat "$FAKE/user_version" ;;
  *--keep-days*) echo "/app/backups/crm-$(wc -l < "$FAKE/docker.log").db" ;;
  *" ps "*) echo "app: Up (healthy)" ;;
esac
"""


class Deployment:
    def __init__(self, root: Path):
        self.root = root
        self.home, self.fake = root / "home", root / "fake"
        self.origin, self.checkout, self.server = root / "origin.git", root / "main", root / "server"
        (root / "bin").mkdir()
        self.home.mkdir()
        self.fake.mkdir()
        for name, text in (("ssh", SSH_STUB), ("docker", DOCKER_STUB)):
            stub = root / "bin" / name
            stub.write_text(text)
            stub.chmod(0o755)
        self.env = {
            "PATH": f"{root / 'bin'}:{os.environ['PATH']}",
            "HOME": str(self.home),
            "FAKE": str(self.fake),
            "GIT_CONFIG_NOSYSTEM": "1",
            **{f"GIT_{who}_{what}": "test@example.com" for who in ("AUTHOR", "COMMITTER") for what in ("NAME", "EMAIL")},
        }
        (self.fake / "user_version").write_text("1\n")

        self.git(root, "init", "-q", "--bare", "-b", "main", str(self.origin))
        self.git(root, "clone", "-q", str(self.origin), str(self.checkout))
        (self.checkout / "scripts").mkdir()
        (self.checkout / "app").mkdir()
        shutil.copy(REPO / "scripts/cd.sh", self.checkout / "scripts/cd.sh")
        dryrun = self.checkout / "scripts/migration-dryrun.sh"
        dryrun.write_text('#!/bin/sh\necho "migration dry run ran"\ntest ! -e "$FAKE/migration-fails"\n')
        dryrun.chmod(0o755)
        (self.checkout / ".gitignore").write_text("/.cd-state\n")
        self.v1 = self.release(schema=1)
        self.git(root, "clone", "-q", str(self.origin), str(self.server))

        self.config = self.home / ".secrets/agent-crm/sevasek/deploy.env"
        self.config.parent.mkdir(parents=True)
        self.config.write_text(f"DEPLOY_HOST=fake-host\nDEPLOY_USER=fake-user\nDEPLOY_PATH={self.server}\n")

    def git(self, cwd, *args):
        return subprocess.run(
            ["git", *args], cwd=cwd, env=self.env, check=True, capture_output=True, text=True
        ).stdout.strip()

    def release(self, schema=1):
        """Commit a new version to the default branch and return its SHA."""
        (self.checkout / "app/database.py").write_text(f"SCHEMA_VERSION = {schema}\n")
        self.git(self.checkout, "add", "-A")
        self.git(self.checkout, "commit", "-q", "--allow-empty", "-m", f"schema {schema}")
        self.git(self.checkout, "push", "-q", "origin", "HEAD:main")
        return self.git(self.checkout, "rev-parse", "HEAD")

    def cd(self, *args, cwd=None):
        return subprocess.run(
            [str((cwd or self.checkout) / "scripts/cd.sh"), *args],
            env=self.env, capture_output=True, text=True, timeout=60,
        )

    def deploy(self, sha):
        assert self.cd().returncode == 0
        return self.cd("--apply", sha)

    def fail(self, subcommand=""):
        (self.fake / "fail").write_text(subcommand)

    @property
    def live(self):
        return self.git(self.server, "rev-parse", "HEAD")

    @property
    def docker_calls(self):
        log = self.fake / "docker.log"
        return log.read_text() if log.exists() else ""


@pytest.fixture()
def dep(tmp_path):
    return Deployment(tmp_path)


def test_missing_config_names_the_file_and_the_variables(dep):
    dep.config.unlink()
    result = dep.cd("--status")
    assert result.returncode == 1
    for expected in (str(dep.config), "DEPLOY_HOST", "DEPLOY_USER", "DEPLOY_PATH"):
        assert expected in result.stderr


def test_config_value_cannot_inject_a_remote_command(dep):
    dep.config.write_text(f"DEPLOY_HOST=h\nDEPLOY_USER=u\nDEPLOY_PATH=/x;touch {dep.fake}/pwned\n")
    assert dep.cd("--status").returncode == 1
    assert not (dep.fake / "pwned").exists()


def test_status_shows_the_live_version(dep):
    dep.release()
    result = dep.cd("--status")
    assert result.returncode == 0
    assert dep.v1 in result.stdout


def test_dry_run_shows_the_target_and_changes_nothing(dep):
    v2 = dep.release()
    result = dep.cd()
    assert result.returncode == 0
    assert f"--apply {v2}" in result.stdout
    assert dep.live == dep.v1
    assert " build" not in dep.docker_calls and " up " not in dep.docker_calls


def test_apply_backs_up_then_builds_then_starts(dep):
    v2 = dep.release()
    result = dep.deploy(v2)
    assert result.returncode == 0, result.stderr
    assert dep.live == v2
    calls = dep.docker_calls
    assert calls.index("app.backup") < calls.index(" build") < calls.index(" up ")


def test_apply_without_a_dry_run_is_refused(dep):
    assert "no dry run" in dep.cd("--apply", dep.release()).stderr
    assert dep.live == dep.v1


def test_apply_of_another_sha_is_refused(dep):
    dep.release()
    assert "the dry run was for" in dep.deploy(dep.v1).stderr
    assert dep.live == dep.v1


def test_apply_is_refused_when_main_has_moved(dep):
    v2 = dep.release()
    dep.cd()
    dep.release()
    assert "no longer the head" in dep.cd("--apply", v2).stderr
    assert dep.live == dep.v1


def test_apply_is_refused_when_live_has_changed(dep):
    v2, v3 = dep.release(), dep.release()
    dep.cd()
    dep.git(dep.server, "fetch", "-q")
    dep.git(dep.server, "checkout", "-q", v2)
    assert "live version changed" in dep.cd("--apply", v3).stderr
    assert dep.live == v2


def test_apply_is_refused_after_an_hour(dep):
    v2 = dep.release()
    dep.cd()
    state = dep.checkout / ".cd-state"
    lines = [f"time={int(line[5:]) - 3601}" if line.startswith("time=") else line
             for line in state.read_text().splitlines()]
    state.write_text("\n".join(lines) + "\n")
    assert "over an hour old" in dep.cd("--apply", v2).stderr
    assert dep.live == dep.v1


def test_apply_from_a_worktree_is_refused(dep):
    v2 = dep.release()
    worktree = dep.root / "worktree"
    dep.git(dep.checkout, "worktree", "add", "-q", "--detach", str(worktree))
    assert dep.cd(cwd=worktree).returncode == 0
    assert "main checkout" in dep.cd("--apply", v2, cwd=worktree).stderr
    assert dep.live == dep.v1


def test_uncommitted_server_edits_stop_a_deploy(dep):
    v2 = dep.release()
    (dep.server / "app/database.py").write_text("SCHEMA_VERSION = 1  # hand edit\n")
    assert "uncommitted changes" in dep.deploy(v2).stderr
    assert dep.live == dep.v1


@pytest.mark.parametrize("step", ["app.backup", " build"])
def test_failure_before_the_restart_leaves_the_live_version(dep, step):
    v2 = dep.release()
    dep.fail(step)
    assert dep.deploy(v2).returncode == 1
    assert dep.live == dep.v1
    assert " up " not in dep.docker_calls


def test_failed_migration_dry_run_needs_an_explicit_override(dep):
    v2 = dep.release(schema=2)
    (dep.fake / "migration-fails").touch()
    assert "migration dry run failed" in dep.deploy(v2).stderr
    assert dep.live == dep.v1
    assert dep.cd("--apply", v2, "--accept-migration-changes").returncode == 0
    assert dep.live == v2


def test_rollback_returns_to_the_last_healthy_version(dep):
    """Two failed deploys in a row must not make the first one the rollback target."""
    for _ in range(2):
        sha = dep.release()
        dep.fail(" up ")
        assert dep.deploy(sha).returncode == 1
    assert "did not finish healthy" in dep.cd("--status").stdout
    dep.fail()
    result = dep.cd("--rollback")
    assert result.returncode == 0, result.stderr
    assert dep.live == dep.v1
    assert "no previous version" in dep.cd("--rollback").stderr


def test_rollback_over_a_migration_needs_restore_db(dep):
    v2 = dep.release(schema=2)
    dep.deploy(v2)
    (dep.fake / "user_version").write_text("2\n")
    backup = dep.git(dep.server, "config", "crm-deploy.backup")

    refused = dep.cd("--rollback")
    assert refused.returncode == 1 and "--restore-db" in refused.stderr
    assert dep.live == v2

    assert dep.cd("--rollback", "--restore-db").returncode == 0
    assert dep.live == dep.v1
    calls = dep.docker_calls
    restore = calls.index(f"--restore {backup}")
    # The last backup is taken once nothing can write any more.
    assert calls.index(" stop") < calls.rindex("--keep-days") < restore < calls.rindex(" up ")


def test_no_restore_without_a_backup_of_the_stopped_database(dep):
    v2 = dep.release(schema=2)
    dep.deploy(v2)
    (dep.fake / "fail-after-stop").write_text("--keep-days")
    result = dep.cd("--rollback", "--restore-db")
    assert result.returncode == 1
    assert "--restore " not in dep.docker_calls
    assert dep.live == v2
    assert dep.docker_calls.rstrip().endswith(" start")


def test_reapplying_the_live_version_keeps_the_rollback_target(dep):
    v2 = dep.release(schema=2)
    dep.deploy(v2)
    backup = dep.git(dep.server, "config", "crm-deploy.backup")
    assert dep.deploy(v2).returncode == 0
    assert dep.git(dep.server, "config", "crm-deploy.previous") == dep.v1
    assert dep.git(dep.server, "config", "crm-deploy.backup") == backup


def test_failed_reapply_of_a_healthy_version_keeps_it_as_the_next_rollback_target(dep):
    v2 = dep.release(schema=2)
    dep.deploy(v2)
    first_backup = dep.git(dep.server, "config", "crm-deploy.backup")
    dep.fail(" up ")
    assert dep.deploy(v2).returncode == 1
    dep.fail()
    assert dep.deploy(dep.release(schema=3)).returncode == 0
    assert dep.git(dep.server, "config", "crm-deploy.previous") == v2
    assert dep.git(dep.server, "config", "crm-deploy.backup") != first_backup


def test_failed_rollback_keeps_its_target_and_backup(dep):
    """The database may still be the newer one, so a new backup would not fit the old code."""
    dep.deploy(dep.release(schema=2))
    backup = dep.git(dep.server, "config", "crm-deploy.backup")
    dep.fail("--restore ")
    assert dep.cd("--rollback", "--restore-db").returncode == 1
    dep.fail()
    assert dep.deploy(dep.release(schema=3)).returncode == 0
    assert dep.git(dep.server, "config", "crm-deploy.previous") == dep.v1
    assert dep.git(dep.server, "config", "crm-deploy.backup") == backup


def test_dry_run_when_the_live_commit_is_not_in_this_repo(dep):
    dep.git(dep.server, "commit", "-q", "--allow-empty", "-m", "made on the server")
    v2 = dep.release(schema=2)
    result = dep.cd()
    assert result.returncode == 0, result.stderr
    assert "Schema: unknown -> 2" in result.stdout
    assert "migration dry run ran" in result.stdout
    assert f"--apply {v2}" in result.stdout
