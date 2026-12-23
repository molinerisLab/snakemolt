"""Cross-checkout reuse, cache sharing and isolation on real Git checkouts."""

import os
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

import pytest

from snakemolt import lifecycle, yamlio
from snakemolt.project import Project

from .conftest import WorkflowProject, command_environment, run_command

pytestmark = pytest.mark.integration
TOP_WORDS_OUTPUT = "results/stats/top_words.tsv"


@pytest.fixture
def baseline(example):
    example.snakemolt("new", "base")
    example.commit()
    return example


def create_checkout(source_project, name="experiment", *, clone=False):
    root = source_project.root.parent / name
    if clone:
        source_project.git("clone", "-q", str(source_project.root), str(root))
    else:
        source_project.git("worktree", "add", "-q", "-b", name, str(root))
    return WorkflowProject(root)


def test_shared_envs_and_data_hint(baseline):
    source_project = baseline
    destination_project = create_checkout(source_project)
    destination_project.git("rm", "-qr", "data")
    destination_project.commit()
    command_output = destination_project.snakemolt("restore").stdout
    assert "not linked automatically" in command_output and "Linked .snakemolt/envs" in command_output
    assert not os.path.lexists(destination_project.root / "data")
    link = destination_project.root / ".snakemolt/envs"
    assert not os.path.isabs(os.readlink(link))
    assert link.samefile(source_project.root / ".snakemolt/envs")
    assert "Linked" not in destination_project.snakemolt("restore").stdout
    assert not destination_project.git("status", "--porcelain")
    (link / "cached").touch()
    source_project.git("worktree", "remove", str(destination_project.root))
    assert (source_project.root / ".snakemolt/envs/cached").exists()


def test_preserves_local_envs_and_warns_on_readonly_main(baseline, monkeypatch):
    source_project = baseline
    destination_project = create_checkout(source_project)
    local = destination_project.root / ".snakemolt/envs"
    local.mkdir(parents=True)
    destination_project.snakemolt("new", "local")
    assert not local.is_symlink()
    local.rmdir()
    mkdir = Path.mkdir

    def readonly(self, *args, **kwargs):
        if self == source_project.root / ".snakemolt/envs":
            raise PermissionError("read-only main")
        return mkdir(self, *args, **kwargs)

    monkeypatch.setattr(Path, "mkdir", readonly)
    result = lifecycle.restore(Project(destination_project.root))
    assert any("Warning" in note and "read-only main" in note for note in result.notes)
    assert (destination_project.root / "results/base/workflow").is_symlink()
    assert not os.path.lexists(local)


@pytest.mark.parametrize("clone,flag", [(False, "--copy"), (True, "--hardlink"), (False, "--reuse-results")])
def test_derive_from_uses_local_definition_and_inherits_verified_results(baseline, clone, flag, request):
    if flag == "--reuse-results":
        request.getfixturevalue("reflinks")
    source_project = baseline
    source_project.snakemake("base")
    destination_project = create_checkout(source_project, clone=clone)
    destination_project.append("config/base.yaml", "stats: {top_n: 2}\n")
    destination_project.commit()
    args = ("derive", "base", "kid", "--from", str(source_project.root), flag)
    preview = destination_project.snakemolt(*args, "--dry-run").stdout
    assert str(source_project.root / "results/base") in preview
    assert (
        not (destination_project.root / "results").exists()
        and not (destination_project.root / ".snakemolt").exists()
    )
    command_output = destination_project.snakemolt(*args).stdout
    assert str(source_project.root) in command_output
    assert ("Warning:" in command_output) == (flag == "--hardlink")
    assert (destination_project.root / ".snakemolt/envs").is_symlink() == (not clone)
    lineage = destination_project.read("config/lineage/kid.yaml")
    assert str(source_project.root) not in lineage and "top_n: 2" in lineage
    assert yamlio.loads(lineage)["derived"]["reuse"]["metadata_records"] == 5
    output = destination_project.root / "results/kid" / TOP_WORDS_OUTPUT
    assert output.samefile(source_project.root / "results/base" / TOP_WORDS_OUTPUT) == (flag == "--hardlink")
    assert (
        "inherited: written in base"
        in destination_project.snakemolt("trace", f"results/kid/{TOP_WORDS_OUTPUT}").stdout
    )
    destination_project.commit()
    dry_run_output = destination_project.snakemake("kid", "-n").stdout
    assert "rule stats_top_words:" in dry_run_output and "rule count_words:" not in dry_run_output
    destination_project.snakemake("kid")
    assert len(output.read_text().splitlines()) == 3
    assert len(source_project.read(f"results/base/{TOP_WORDS_OUTPUT}").splitlines()) == 6


def test_restore_changed_older_input_rebuilds_only_affected_jobs(baseline):
    source_project = baseline
    source_project.snakemake("base")
    destination_project = create_checkout(source_project, clone=True)
    destination_project.write("data/s1.txt", "different " * 100 + "\n")
    os.utime(destination_project.root / "data/s1.txt", (1, 1))
    destination_project.commit()
    args = ("restore", "base", "--from", str(source_project.root), "--copy")
    preview = destination_project.snakemolt(*args, "--dry-run").stdout
    assert "changed external input" in preview and "s1.counts.tsv" in preview
    assert "all.counts.tsv" in preview and "top_words.tsv" in preview
    assert (
        not (destination_project.root / "results").exists()
        and not (destination_project.root / ".snakemolt").exists()
    )
    command_output = destination_project.snakemolt(*args).stdout
    assert "changed external input" in command_output
    workdir = destination_project.root / "results/base"
    assert not (workdir / "results/count/s1.counts.tsv").exists()
    assert not (workdir / TOP_WORDS_OUTPUT).exists()
    assert (workdir / "results/count/s2.counts.tsv").exists()
    assert "inherited" in destination_project.snakemolt("trace", "results/base/results/count/s2.counts.tsv").stdout
    destination_project.snakemake("base")
    assert "different\t100" in (workdir / TOP_WORDS_OUTPUT).read_text()
    assert not destination_project.git("status", "--porcelain")


@pytest.mark.parametrize("change, reused", [("none", True), ("other content", False), ("source newer", False)])
def test_input_without_checksum_is_compared_with_the_source(baseline, change, reused):
    source_project = baseline
    source_project.snakemake("base", "--max-checksum-file-size", "0")
    destination_project = create_checkout(source_project)
    if change == "other content":
        destination_project.write("data/s1.txt", "other words here\n")
    elif change == "source newer":
        (source_project.root / "data/s1.txt").touch()
    destination_project.snakemolt("derive", "base", "kid", "--from", str(source_project.root), "--copy")
    counts = destination_project.root / "results/kid/results/count"
    assert (counts / "s1.counts.tsv").exists() is reused
    assert (counts / "s2.counts.tsv").exists()


def test_reuse_flags_and_preflight_are_atomic(baseline):
    source_project = baseline
    source_project.snakemolt("new", "other")
    source_project.commit()
    destination_project = create_checkout(source_project)
    source = ("--from", str(source_project.root))
    for args in [
        ("restore", "--copy"), ("restore", *source), ("restore", "--dry-run"),
        ("restore", "--copy", "--from", "."), ("restore", "--copy", "--hardlink", *source),
        ("derive", "base", "kid", *source), ("derive", "base", "kid", "--dry-run"),
        ("derive", "base", "kid", "--copy", "--from", "missing"),
    ]:
        assert destination_project.snakemolt(*args, check=False).returncode == 2
    assert "--from" in destination_project.snakemolt("derive", "base", "kid", "--copy", check=False).stderr
    args = ("restore", "base", "other", *source, "--copy")
    locks = source_project.root / "results/other/.snakemake/locks"
    locks.mkdir(parents=True)
    (locks / "0.input.lock").touch()
    for command_args in (args, ("derive", "other", "kid", *source, "--copy")):
        error_message = destination_project.snakemolt(*command_args, check=False).stderr
        assert "lock" in error_message and str(source_project.root / "results/other") in error_message
    assert not (destination_project.root / "results/base").exists()
    assert not os.path.lexists(destination_project.root / ".snakemolt/envs")
    (locks / "0.input.lock").unlink()
    (source_project.root / "results/other").rename(source_project.root / "results/moved")
    assert str(source_project.root / "results/other") in destination_project.snakemolt(*args, check=False).stderr
    (source_project.root / "results/moved").rename(source_project.root / "results/other")
    (destination_project.root / "results").mkdir(exist_ok=True)
    (destination_project.root / "results/other").symlink_to("missing")
    assert "already exists" in destination_project.snakemolt(*args, check=False).stderr
    assert not (destination_project.root / "results/base").exists()
    (destination_project.root / "results/other").unlink()
    destination_project.snakemolt(*args)
    assert "already exists" in destination_project.snakemolt(*args, check=False).stderr
    destination_project.snakemolt("derive", "base", "kid", "--from", ".", "--copy")


def test_concurrent_conda_creation_uses_permanent_prefix(baseline, tmp_path, monkeypatch):
    """Run real Snakemake with an offline Conda stand-in that embeds its installation path."""
    source_project = baseline
    source_project.write("workflow/envs/count.yaml", "dependencies: [count]\n")
    rule = "workflow/rules/count.smk"
    source_project.write(
        rule,
        source_project.read(rule).replace("    shell:", '    conda: "../envs/count.yaml"\n    shell:', 1),
    )
    source_project.commit()
    fake = tmp_path / "fake"
    (fake / "bin").mkdir(parents=True)
    (fake / "bin/activate").write_text('export PATH="$1/bin:$PATH"\n')
    conda = fake / "bin/conda"
    conda.write_text("""#!/bin/sh
set -eu
case "$1" in
    info) printf '{"conda_prefix":"%s","platform":"linux-64"}' "$FAKE" ;;
    clean) exit 0 ;;
    config) echo '{"get":{"channel_priority":"strict"}}' ;;
    --version) echo 'conda 25.1.0' ;;
    env)
        while [ "$1" != "--prefix" ]; do shift; done
        echo "$2" >> "$FAKE/created"
        mkdir -p "$2/bin"
        sleep 1
        printf '#!/bin/sh\\ncat "%s/value"\\n' "$2" > "$2/bin/count"
        chmod +x "$2/bin/count"
        echo ok > "$2/value"
        ;;
    *) exit 1 ;;
esac
""")
    conda.chmod(0o755)
    monkeypatch.setenv("FAKE", str(fake))
    extra = {"PATH": str(fake / "bin") + os.pathsep + command_environment()["PATH"]}
    linked_projects = [create_checkout(source_project, name) for name in ("left", "right")]
    for destination_project in linked_projects:
        destination_project.snakemolt("restore", "base")
    with ThreadPoolExecutor(max_workers=2) as pool:
        list(
            pool.map(
                lambda destination_project: destination_project.snakemake(
                    "base", "--sdm", "conda", extra_env=extra
                ),
                linked_projects,
            )
        )
    created_prefixes = (fake / "created").read_text().splitlines()
    assert len(created_prefixes) == 1
    assert Path(created_prefixes[0]).parent == (source_project.root / ".snakemolt/envs").resolve()
    for destination_project in linked_projects:
        source_project.git("worktree", "remove", str(destination_project.root))
    assert run_command([created_prefixes[0] + "/bin/count"], source_project.root).stdout.strip() == "ok"
    source_project.snakemolt("run", "base", "-c1", "--sdm", "conda", extra_env=extra)
    assert (fake / "created").read_text().splitlines() == created_prefixes


def test_multi_restore_rolls_back_after_first_move(baseline):
    source_project = baseline
    source_project.snakemolt("new", "other")
    source_project.commit()
    source_project.snakemake("base")
    destination_project = create_checkout(source_project)
    args = ("restore", "base", "other", "--from", str(source_project.root), "--hardlink")
    result = destination_project.snakemolt(*args, check=False, extra_env={"SNAKEMOLT_FAULT_AT": "after-move:base"})
    assert result.returncode and "injected fault" in result.stderr
    assert not list((destination_project.root / "results").iterdir())
    assert not os.path.lexists(destination_project.root / ".snakemolt/envs")
    assert "in-place writes" in destination_project.snakemolt(*args, "--dry-run").stdout
    assert "Warning:" in destination_project.snakemolt(*args).stdout
    assert (destination_project.root / "results/base" / TOP_WORDS_OUTPUT).samefile(
        source_project.root / "results/base" / TOP_WORDS_OUTPUT
    )
    assert (destination_project.root / "results/other/workflow").is_symlink()
    metadata_path = next((source_project.root / "results/base/.snakemake/metadata").iterdir())
    assert not metadata_path.samefile(destination_project.root / metadata_path.relative_to(source_project.root))


def test_restore_reflinks_after_workflow_change(baseline, reflinks):
    source_project = baseline
    source_project.snakemake("base")
    destination_project = create_checkout(source_project)
    rule = "workflow/rules/count.smk"
    destination_project.write(
        rule, destination_project.read(rule).replace("cat {input.counts}", "cat  {input.counts}")
    )
    destination_project.commit()
    destination_project.snakemolt("restore", "base", "--from", str(source_project.root), "--reuse-results")
    assert not (destination_project.root / "results/base" / TOP_WORDS_OUTPUT).samefile(
        source_project.root / "results/base" / TOP_WORDS_OUTPUT
    )
    dry_run_output = destination_project.snakemake("base", "-n").stdout
    assert "rule merge_counts:" in dry_run_output and "rule count_words:" not in dry_run_output
    assert "rule stats_top_words:" in dry_run_output
