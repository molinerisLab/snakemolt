"""``snakemolt save`` commits everything for a user who does not know Git."""

import sys

import pytest

from .conftest import WorkflowProject, run_command

pytestmark = pytest.mark.integration
WITHOUT_IDENTITY = ["env", "-u", "GIT_AUTHOR_NAME", "-u", "GIT_AUTHOR_EMAIL", "-u", "GIT_COMMITTER_NAME",
                    "-u", "GIT_COMMITTER_EMAIL", "GIT_CONFIG_GLOBAL=/dev/null", "GIT_CONFIG_SYSTEM=/dev/null"]


def state(project):
    return project.git("rev-parse", "HEAD"), project.git("diff", "--cached", "--name-only")


def test_save_lists_and_commits_everything(example):
    example.append("config/defaults.yaml", "# note\n")
    (example.root / "data/s3.txt").unlink()
    example.write("data/campione è [1].txt", "words\n")
    out = example.snakemolt("save", "-m", "Try a change").stdout
    for line in ("changed  config/defaults.yaml", "deleted  data/s3.txt", "new      data/campione è [1].txt",
                 "git add -A", "git commit"):
        assert line in out
    assert example.git("status", "--porcelain") == ""
    assert example.git("log", "-1", "--format=%s").strip() == "Try a change"


def test_save_without_changes(example):
    before = state(example)
    assert "Nothing to save." in example.snakemolt("save", "-m", "x").stdout
    assert state(example) == before


def test_dry_run_changes_nothing(example):
    example.write("notes.txt", "x\n")
    before = state(example)
    out = example.snakemolt("save", "-m", "x", "--dry-run").stdout
    assert "new      notes.txt" in out and "git add" not in out
    assert state(example) == before


def nested_repository(project):
    project.write("workflow/modules/cloned/Snakefile", "")
    WorkflowProject(project.root / "workflow/modules/cloned").git("init", "-q")


def large_file(project):
    project.write("data/big.txt", "x" * 10_000_001)


def merge_with_conflicts(project):
    project.git("checkout", "-qb", "other")
    project.write("data/s1.txt", "theirs\n")
    project.commit()
    project.git("checkout", "-q", "main")
    project.write("data/s1.txt", "ours\n")
    project.commit()
    run_command(["git", "merge", "other"], project.root, check=False)


def detached_head(project):
    project.git("checkout", "-q", "--detach")
    project.write("notes.txt", "x\n")


def results_link(project):
    (project.root.parent / "scratch").mkdir()
    (project.root / "results").symlink_to(project.root.parent / "scratch")


@pytest.mark.parametrize("problem, message", [
    (nested_repository, "workflow/modules/cloned/.git"),
    (large_file, "--allow-large"),
    (merge_with_conflicts, "git merge --abort"),
    (detached_head, "not on a branch"),
    (results_link, "/results"),
])
def test_save_refuses_and_stages_nothing(example, problem, message):
    problem(example)
    before = state(example)
    failure = example.snakemolt("save", "-m", "x", check=False)
    assert failure.returncode == 2 and message in failure.stderr
    assert state(example) == before


def test_save_needs_a_name_and_email(example):
    example.git("config", "user.useConfigOnly", "true")
    example.write("notes.txt", "x\n")
    before = state(example)
    command = [*WITHOUT_IDENTITY, sys.executable, "-m", "snakemolt", "save", "-m", "x"]
    failure = run_command(command, example.root, check=False)
    assert failure.returncode == 2
    assert "git config --global user.name" in failure.stderr and "git config --global user.email" in failure.stderr
    assert state(example) == before
    example.git("config", "user.name", "Someone")
    example.git("config", "user.email", "someone@example.org")
    run_command(command, example.root)
    assert example.git("log", "-1", "--format=%an").strip() == "Someone"


def test_save_needs_the_repository_root(tmp_path):
    run_command(["git", "init", "-q", "."], tmp_path)
    run_command([sys.executable, "-m", "snakemolt", "init", "proj"], tmp_path)
    failure = WorkflowProject(tmp_path / "proj").snakemolt("save", "-m", "x", check=False)
    assert failure.returncode == 2 and "root of its Git repository" in failure.stderr


def test_allow_large(example):
    large_file(example)
    example.snakemolt("save", "-m", "x", "--allow-large")
    assert "data/big.txt" in example.git("ls-files")
