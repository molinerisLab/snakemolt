"""Managed variants use real Git worktrees and the example Snakemake workflow."""

import pytest

from .conftest import WorkflowProject

pytestmark = pytest.mark.integration


@pytest.fixture
def base(example):
    example.snakemolt("new", "base")
    example.commit()
    return example


def trial_checkout(base):
    return WorkflowProject(base.root.parent / "proj-variants" / "trial")


def test_copy_and_run(base):
    base.snakemolt("run", "base", "-c1")
    trial = trial_checkout(base)
    args = ("derive", "base", "trial", "--worktree", "--copy")
    before = base.git("worktree", "list")
    assert "metadata records" in base.snakemolt(*args, "--dry-run").stdout
    assert before == base.git("worktree", "list")
    assert not trial.root.exists()
    base.snakemolt(*args)
    assert trial.git("branch", "--show-current").strip() == "variants/trial"
    results = base.root / "results/trial"
    assert (trial.root / "results/trial").samefile(results)
    assert (results / "workflow").samefile(trial.root / "workflow")
    assert (results / ".snakemake/metadata").is_dir()
    assert list((results / ".runs").rglob("*.yaml"))
    summary = "results/stats/top_words.tsv"
    original = base.read("results/base/" + summary)
    assert (results / summary).read_text() == original
    trial.append("config/trial.yaml", "stats: {top_n: 1}\n")
    trial.commit()
    trial.snakemolt("check")
    assert "no analysis" not in base.snakemolt("check").stdout
    counts = results / "results/count/s1.counts.tsv"
    timestamp = counts.stat().st_mtime_ns
    base.snakemolt("run", "trial", "-c1")
    assert counts.stat().st_mtime_ns == timestamp
    assert len((results / summary).read_text().splitlines()) == 2
    assert base.read("results/base/" + summary) == original
    base.git("worktree", "remove", str(trial.root))
    assert (results / summary).exists()


def test_nested_variant(base):
    trial = trial_checkout(base)
    base.snakemolt("derive", "base", "trial", "--worktree")
    trial.commit()
    base.append("workflow/Snakefile", "\n# main only\n")
    base.commit()
    assert "main only" not in trial.read("workflow/Snakefile")
    base.snakemolt("derive", "trial", "grandchild", "--worktree")
    grandchild = WorkflowProject(trial.root.parent / "grandchild")
    assert grandchild.git("rev-parse", "HEAD") == trial.git("rev-parse", "HEAD")
    assert (base.root / "results/grandchild/config.yaml").samefile(grandchild.root / "config/grandchild.yaml")


def test_failed_transfer(base):
    (base.root / "results/base/.snakemake/locks").mkdir(parents=True)
    (base.root / "results/base/.snakemake/locks/0.input.lock").touch()
    failure = base.snakemolt("derive", "base", "trial", "--worktree", "--copy", check=False)
    assert "holds a lock" in failure.stderr
    assert not trial_checkout(base).root.exists()
    assert not base.git("branch", "--list", "variants/trial")
    assert not (base.root / "results/trial").exists()


def test_reflink_isolation(base, reflinks):
    base.snakemolt("run", "base", "-c1")
    base.snakemolt("derive", "base", "trial", "--worktree", "--reuse-results")
    parent = base.root / "results/base/results/count/s1.counts.tsv"
    child = base.root / "results/trial/results/count/s1.counts.tsv"
    original = parent.read_text()
    assert child.read_text() == original
    child.write_text("trial")
    assert parent.read_text() == original
    parent.write_text("base")
    assert child.read_text() == "trial"


def test_changed_input_excludes_dependents(base):
    base.snakemolt("run", "base", "-c1")
    base.append("data/s1.txt", "extra\n")
    base.commit()
    args = ("derive", "base", "trial", "--worktree", "--copy")
    assert "s1.counts.tsv" in base.snakemolt(*args, "--dry-run").stdout
    base.snakemolt(*args)
    counts = base.root / "results/trial/results/count"
    assert not (counts / "s1.counts.tsv").exists()
    assert (counts / "s2.counts.tsv").exists()
    assert not (counts / "all.counts.tsv").exists()


@pytest.mark.parametrize("reason", ["dirty", "branch", "result", "invalid", "hardlink"])
def test_failed_preflight(base, reason):
    if reason == "dirty":
        base.append("workflow/Snakefile", "# pending")
    elif reason == "branch":
        base.git("branch", "variants/trial")
    elif reason == "result":
        base.write("results/trial/note", "keep")
    branches = base.git("branch", "--list")
    child = "../trial" if reason == "invalid" else "trial"
    flag = "--hardlink" if reason == "hardlink" else "--copy"
    failure = base.snakemolt("derive", "base", child, "--worktree", flag, check=False)
    assert failure.returncode == 2
    assert base.git("branch", "--list") == branches
    assert not trial_checkout(base).root.exists()
    if reason == "result":
        assert base.read("results/trial/note") == "keep"


def test_transfer_fault(base):
    base.snakemolt("run", "base", "-c1")
    failure = base.snakemolt("derive", "base", "trial", "--worktree", "--copy", check=False,
                             extra_env={"SNAKEMOLT_FAULT_AT": "reuse-after-first-file"})
    assert "injected fault" in failure.stderr
    assert not (base.root / "results/trial").exists()
    assert not trial_checkout(base).root.exists()
    assert not base.git("branch", "--list", "variants/trial")
