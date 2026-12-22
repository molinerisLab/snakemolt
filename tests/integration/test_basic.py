import os
import pytest

pytestmark = pytest.mark.integration


def test_new_run_inside_and_via_cli_give_same_records(example):
    project = example
    project.snakemolt("new", "airway")
    project.commit()
    project.snakemake("airway")
    assert "the\t5" in project.read("results/airway/results/stats/top_words.tsv")
    # plain snakemake from the root, with nothing to do: no new record
    command_result = project.snakemolt("run", "airway", "-c1")
    assert "Nothing to be done" in command_result.stderr + command_result.stdout
    run_records = project.run_records("airway")
    assert len(run_records) == 1
    run_record = run_records[0]
    assert run_record["outcome"] == "succeeded" and run_record["mode"] == "normal" and not run_record["divergent"]
    assert run_record["git"]["dirty"] is False and run_record["git"]["commit"]
    writer_states = {writer["path"]: writer["state"] for writer in run_record["writers"]}
    assert writer_states["results/stats/top_words.tsv"] == "recorded"
    assert writer_states["results/count/s1.counts.tsv"] == "recorded"

    # the same run through the wrapper writes an equivalent record
    project.snakemolt("run", "airway", "-c1", "--forceall")
    run_records = project.run_records("airway")
    direct_run, cli_run = run_records
    for key in ("analysis", "lineage", "config", "versions", "cli_overrides", "divergent", "overrides", "software"):
        assert direct_run[key] == cli_run[key], key
    assert {writer["path"] for writer in direct_run["writers"]} == {writer["path"] for writer in cli_run["writers"]}


def test_derive_follows_parent(example):
    project = example
    project.snakemolt("new", "airway")
    project.commit()
    project.snakemolt("derive", "airway", "kid")
    project.append("config/kid.yaml", "stats: {top_n: 2}\n")
    project.commit()
    config_output = project.snakemolt("show-config", "kid").stdout
    assert "top_n: 2  # this analysis" in config_output and "min_length: 1  # defaults" in config_output
    # a later parent change reaches the live child
    project.append("config/airway.yaml", "count: {min_length: 3}\n")
    project.commit()
    config_output = project.snakemolt("show-config", "kid").stdout
    assert "min_length: 3  # inherited from airway" in config_output
    lineage_data = project.read("config/lineage/kid.yaml")
    assert "parent: airway" in lineage_data and "project_commit:" in lineage_data
    project.snakemake("kid")
    lines = project.read("results/kid/results/stats/top_words.tsv").splitlines()
    assert len(lines) == 3  # header + 2


def test_derive_refuses_dirty_parent(example):
    project = example
    project.snakemolt("new", "airway")
    command_result = project.snakemolt(
        "derive", "airway", "kid", check=False
    )  # config/airway.yaml not committed yet
    assert command_result.returncode == 2 and "uncommitted" in command_result.stderr
    assert not (project.root / "config/kid.yaml").exists() and not (project.root / "results/kid").exists()


def test_names_and_reuse_of_names(example):
    project = example
    assert project.snakemolt("new", "1bad", check=False).returncode == 2
    assert "already used" in project.snakemolt("new", "count", check=False).stderr  # project rule file count.smk
    project.snakemolt("new", "a")
    assert "already used" in project.snakemolt("new", "a", check=False).stderr


def test_wrong_directory_and_version_mismatch(example):
    project = example
    project.snakemolt("new", "a")
    project.commit()
    project.write("results/stray/config.yaml", "")
    (project.root / "results/stray/workflow").symlink_to("../../workflow")
    command_result = project.snakemake("stray", "-n", check=False)
    assert command_result.returncode != 0 and "no configuration file" in (
        command_result.stdout + command_result.stderr
    )
    project_settings = project.read("snakemolt.toml").replace('version = "0.1', 'version = "9.9')
    project.write("snakemolt.toml", project_settings)
    command_result = project.snakemake("a", "-n", check=False)
    assert "Version mismatch" in command_result.stdout + command_result.stderr


def test_divergent_run(example, tmp_path):
    project = example
    project.snakemolt("new", "a")
    project.commit()
    extra_config = tmp_path / "extra.yaml"
    extra_config.write_text("stats: {top_n: 2}\n")
    project.snakemake("a", "--configfile", str(extra_config))
    run_record = project.run_records("a")[-1]
    assert run_record["divergent"] and run_record["cli_overrides"] == {"stats": {"top_n": 2}}
    assert run_record["config"]["stats"]["top_n"] == 2
    assert "divergent" in project.snakemolt("tree").stdout


def test_touch_run_marks_outputs_unknown(example):
    project = example
    project.snakemolt("new", "a")
    project.commit()
    project.snakemake("a")
    project.write("data/s1.txt", "something else entirely\n")
    project.snakemake("a", "--touch")
    run_record = project.run_records("a")[-1]
    assert run_record["mode"] == "touch"
    assert run_record["writers"] and all(writer["state"] == "unknown" for writer in run_record["writers"])


def test_restore_after_a_clone(example, tmp_path):
    import shutil
    import subprocess

    from .conftest import WorkflowProject

    project = example
    assert project.snakemolt("restore").stdout.startswith("No analyses yet:")
    reuse = ("--from", str(shutil.copytree(project.root, tmp_path / "other", symlinks=True)), "--copy")
    for options in (reuse, (*reuse, "--dry-run")):
        assert project.snakemolt("restore", *options).stdout.startswith("No analyses yet:")
    project.snakemolt("new", "a")
    project.commit()
    project.snakemolt("derive", "a", "b")
    project.snakemolt("override", "b", "count_words")
    project.commit()
    clone = tmp_path / "clone"
    subprocess.run(["git", "clone", "-q", str(project.root), str(clone)], check=True)
    cloned_project = WorkflowProject(clone)
    for command_result in (
        cloned_project.snakemolt("run", "a", "-n", check=False),
        cloned_project.snakemolt("new", "a", check=False),
    ):
        assert command_result.returncode == 2 and "snakemolt restore a" in command_result.stderr
    assert cloned_project.snakemolt("restore", "a").stdout.startswith("Created results/a/:")
    restore_output = cloned_project.snakemolt("restore").stdout
    assert restore_output.startswith("Created results/b/:")
    assert os.readlink(clone / "results/b/modifications.smk") == "../../workflow/rules/b.smk"
    assert "count_words_b" in cloned_project.snakemake("b", "-n").stdout
    (clone / "results/a/config.yaml").unlink()
    assert "Added missing links in results/a/ (config.yaml)" in cloned_project.snakemolt("restore").stdout
    assert cloned_project.snakemolt("restore").stdout.startswith("Every analysis already has")
    assert cloned_project.snakemolt("restore", "nope", check=False).returncode == 2
    assert cloned_project.snakemolt("check").returncode == 0


@pytest.mark.parametrize("bad_args", [
    ["-d", "results/b"],
    ["--directory", "results/b"],
    ["--directory=results/b"],
    ["--dir=results/b"],
    ["-dresults/b"],
    ["-nd", "results/b"],
    ["-s", "workflow/Snakefile"],
    ["--snakefile=workflow/Snakefile"],
    ["--snake=workflow/Snakefile"],
    ["--sn=workflow/Snakefile"],
    ["--sna", "workflow/Snakefile"],
    ["-ns", "workflow/Snakefile"],
])
def test_run_refuses_directory_and_snakefile_flags(example, bad_args):
    project = example
    project.snakemolt("new", "a")
    project.commit()
    command_result = project.snakemolt("run", "a", *bad_args, check=False)
    assert command_result.returncode == 2 and "do not pass" in command_result.stderr


def test_check_run_args_allows_value_flags_T_and_q_before_d():
    from snakemolt.cli import _check_run_args

    _check_run_args(["-T2", "-q", "all"])
    # -T and -q take arguments in Snakemake, so 'd' in '-Td' / '-qd' is their argument, not -d
    _check_run_args(["-Td", "-qd"])
