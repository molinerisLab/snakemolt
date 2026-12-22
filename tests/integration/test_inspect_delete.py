import os

import pytest

from snakemolt import yamlio

pytestmark = pytest.mark.integration

TOP_WORDS_OUTPUT = "results/stats/top_words.tsv"


def create_parent_and_child(project, reuse=False):
    project.snakemolt("new", "par")
    project.commit()
    if reuse:
        project.snakemake("par")
        project.snakemolt("derive", "par", "kid", "--copy")
    else:
        project.snakemolt("derive", "par", "kid")
    project.append("config/kid.yaml", "stats:\n  top_n: 2\n")
    project.snakemolt("override", "kid", "stats_top_words")
    project.append("workflow/rules/kid.smk", "    params:\n        n=1\n")
    project.commit()


def output_lines(command_result):
    return (command_result.stdout + command_result.stderr).splitlines()


def test_diff_now_and_recorded(example):
    project = example
    create_parent_and_child(project)
    diff_lines = output_lines(project.snakemolt("diff", "par", "kid"))
    assert "  /stats/top_n: 5 | 2" in diff_lines
    assert "  stats_top_words: stats_top_words (shared rule) | stats_top_words_kid" in diff_lines
    project.snakemolt("derive", "par", "twin")
    project.commit()
    assert "No differences" in project.snakemolt("diff", "par", "twin").stdout

    command_result = project.snakemolt("diff", "par", "kid", "--recorded", check=False)
    assert command_result.returncode == 2 and "par has no recorded run" in command_result.stderr
    project.snakemake("par")
    project.snakemake("kid")
    diff_lines = output_lines(project.snakemolt("diff", "par", "kid", "--recorded"))
    assert diff_lines[0].startswith("par: run ") and diff_lines[1].startswith("kid: run ")
    assert "  /stats/top_n: 5 | 2" in diff_lines


def test_diff_sees_changed_text_of_a_frozen_copy(example):
    project = example
    project.snakemolt("new", "par")
    project.commit()
    project.snakemolt("override", "par", "stats_top_words")
    project.append("workflow/rules/par.smk", "    params:\n        n=3\n")
    project.commit()
    project.snakemolt("derive", "par", "snap")
    project.commit()
    project.snakemolt("freeze", "snap")
    project.commit()
    assert "No differences" in project.snakemolt("diff", "par", "snap").stdout
    project.write("workflow/rules/par.smk", project.read("workflow/rules/par.smk").replace("n=3", "n=4"))
    project.commit()
    diff_lines = output_lines(project.snakemolt("diff", "par", "snap"))
    assert "  stats_top_words: same versions | different text in stats_top_words_par" in diff_lines


def test_trace_own_inherited_unrecorded_and_touched(example):
    project = example
    create_parent_and_child(project, reuse=True)
    project.snakemake("kid")
    trace_output = project.snakemolt("trace", f"results/kid/{TOP_WORDS_OUTPUT}").stdout
    assert "writer state: recorded" in trace_output and "rule: stats_top_words_kid" in trace_output
    assert "results/kid/.runs/" in trace_output and "inherited" not in trace_output
    # reused from the parent: the record comes from .runs/inherited
    trace_output = project.snakemolt("trace", "results/kid/results/count/s1.counts.tsv").stdout
    assert "inherited: written in par before its results were reused" in trace_output
    # given relative to the working directory
    trace_output = project.snakemolt_from("results/kid", "trace", "results/count/s1.counts.tsv").stdout
    assert "kid:results/count/s1.counts.tsv" in trace_output

    # a write without Snakemolt's hooks has no record
    project.snakemake("par", "--no-hooks", "-R", "stats_top_words")
    trace_output = project.snakemolt("trace", f"results/par/{TOP_WORDS_OUTPUT}").stdout
    assert "warning: Snakemake's metadata shows a later write" in trace_output

    # --touch: the record knows it did not write content
    project.snakemake("kid", "--touch", "--forceall")
    trace_output = project.snakemolt("trace", f"results/kid/{TOP_WORDS_OUTPUT}").stdout
    assert "writer state: unknown" in trace_output and "--touch" in trace_output

    command_result = project.snakemolt("trace", "config/par.yaml", check=False)
    assert command_result.returncode == 2 and "not inside an analysis working directory" in command_result.stderr
    trace_output = project.snakemolt("trace", "results/kid/nothing.txt").stdout
    assert "does not exist now" in trace_output and "No run record and no Snakemake metadata" in trace_output


def test_diff_two_outputs(example):
    project = example
    create_parent_and_child(project)
    project.snakemake("par")
    project.snakemake("kid")
    diff_lines = output_lines(
        project.snakemolt("diff", f"results/par/{TOP_WORDS_OUTPUT}", f"results/kid/{TOP_WORDS_OUTPUT}")
    )
    assert diff_lines[0].startswith(f"par:{TOP_WORDS_OUTPUT} written by: run ")
    assert any(line.endswith("/stats/top_n: 5 | 2") for line in diff_lines)


def test_delete(example):
    project = example
    create_parent_and_child(project)
    project.snakemake("kid")
    command_result = project.snakemolt("delete", "par", check=False)
    assert command_result.returncode == 2 and "live children (kid)" in command_result.stderr
    command_output = project.snakemolt("delete", "kid").stdout
    assert "Deleted analysis 'kid'" in command_output and "results/kid was kept" in command_output
    for relative_path in ("config/kid.yaml", "workflow/rules/kid.smk", "config/lineage/kid.yaml"):
        assert not (project.root / relative_path).exists()
    assert (project.root / "results/kid" / TOP_WORDS_OUTPUT).exists()
    project.commit()
    command_result = project.snakemolt("check")
    assert any(
        line.startswith("warning: results/kid: is a working directory of no analysis")
        for line in output_lines(command_result)
    )

    # frozen children keep their history; --workdir removes the results too
    project.snakemolt("derive", "par", "f")
    project.commit()
    project.snakemolt("freeze", "f")
    project.commit()
    command_output = project.snakemolt("delete", "par", "--workdir").stdout
    assert "Frozen analyses (f) keep 'frozen_from: par'" in command_output
    assert not (project.root / "results/par").exists()
    project.commit()
    assert "from par, deleted" in project.snakemolt("tree").stdout
    assert yamlio.load(project.root / "config/f.yaml")["frozen_from"] == "par"


def test_delete_refuses_dirty_and_running_and_rolls_back(example):
    project = example
    project.snakemolt("new", "a")
    project.commit()
    project.snakemake("a")
    project.append("config/a.yaml", "# edit\n")
    command_result = project.snakemolt("delete", "a", check=False)
    assert command_result.returncode == 2 and "uncommitted changes" in command_result.stderr
    project.git("checkout", "--", "config/a.yaml")
    command_result = project.snakemolt(
        "delete", "a", "--workdir", check=False, extra_env={"SNAKEMOLT_FAULT_AT": "after-trash:a"}
    )
    assert command_result.returncode != 0 and "injected fault" in command_result.stderr
    assert (project.root / "config/a.yaml").exists() and (project.root / "results/a" / TOP_WORDS_OUTPUT).exists()
    command_result = project.snakemolt(
        "delete",
        "a",
        "--workdir",
        check=False,
        extra_env={"SNAKEMOLT_FAULT_AT": "after-trash:a", "SNAKEMOLT_FAULT_MODE": "crash"},
    )
    assert command_result.returncode == 99 and not (project.root / "results/a").exists()
    project.snakemolt("new", "b")  # recovers
    assert (project.root / "config/a.yaml").exists() and (project.root / "results/a" / TOP_WORDS_OUTPUT).exists()
    assert project.git("status", "--porcelain").strip() == "?? config/b.yaml"
    os.makedirs(project.root / "results/a/.snakemake/locks", exist_ok=True)
    (project.root / "results/a/.snakemake/locks/0.input.lock").write_text("x")
    command_result = project.snakemolt("delete", "a", check=False)
    assert command_result.returncode == 2 and "snakemake --unlock" in command_result.stderr


def test_delete_requires_exact_spelling_and_readable_children(example):
    project = example
    project.snakemolt("new", "base")
    project.commit()
    project.snakemolt("derive", "base", "kid")
    project.commit()
    for name in ("BASE", "Defaults"):
        assert project.snakemolt("delete", name, "--workdir", check=False).returncode == 2
    assert (project.root / "config/defaults.yaml").exists()
    project.write("config/kid.yaml", "parent: [\n")
    assert project.snakemolt("delete", "base", "--workdir", check=False).returncode == 2
    assert (project.root / "config/base.yaml").exists() and (project.root / "results/base").exists()


@pytest.mark.parametrize("flag", ["--no-hooks", "--touch", "--drop-metadata"])
def test_diff_rejects_unconfirmed_writer(example, flag):
    project = example
    project.snakemolt("new", "par")
    project.commit()
    project.snakemake("par")
    project.snakemolt("derive", "par", "kid", "--copy")
    project.append("config/kid.yaml", "stats: {top_n: 2}\n")
    project.commit()
    parent_output, child_output = [f"results/{name}/{TOP_WORDS_OUTPUT}" for name in ("par", "kid")]
    assert "inherited" in project.snakemolt("diff", parent_output, child_output).stdout
    project.snakemake("kid", flag)
    result = project.snakemolt("diff", parent_output, child_output, check=False)
    assert result.returncode == 2 and "writer state: unknown" in result.stderr
    assert "written by:" not in result.stderr
    # reuse, like diff, needs a run record that vouches for the output
    command_output = project.snakemolt("derive", "kid", "other", "--copy").stdout
    assert f"stay behind ({TOP_WORDS_OUTPUT})" in command_output


def test_delete_refuses_an_ignored_file_git_never_saw(example):
    project = example
    project.snakemolt("new", "secret")
    project.append(".git/info/exclude", "config/secret.yaml\n")
    project.append("config/secret.yaml", "stats: {top_n: 111}\n")
    command_result = project.snakemolt("delete", "secret", check=False)
    assert (
        command_result.returncode == 2
        and "config/secret.yaml (ignored by Git, so in no commit)" in command_result.stderr
    )
    assert (project.root / "config/secret.yaml").is_file()


@pytest.mark.parametrize("where", ["gitignore", "global"])
def test_new_refuses_a_file_git_ignores(example, tmp_path, where):
    project = example
    if where == "gitignore":
        project.append(".gitignore", "config/hidden.yaml\n")
        project.commit()
    else:
        (tmp_path / "global-ignore").write_text("hidden.yaml\n")
        project.git("config", "core.excludesFile", str(tmp_path / "global-ignore"))
    command_result = project.snakemolt("new", "hidden", check=False)
    assert (
        command_result.returncode == 2
        and "config/hidden.yaml" in command_result.stderr
        and "ignored by Git" in command_result.stderr
    )
    assert not (project.root / "config/hidden.yaml").exists()


def test_diff_sees_rules_each_analysis_adds(example):
    project = example
    project.snakemolt("new", "base")
    project.commit()
    for analysis_name in ("kid", "other"):
        project.snakemolt("derive", "base", analysis_name)
        project.write(
            f"workflow/rules/{analysis_name}.smk",
            f"#: @module: {analysis_name}\n\n#: @summary: x\nrule extra_{analysis_name}:\n"
            f'    output: "results/extra.txt"\n    shell: "echo {analysis_name} > {{output}}"\n',
        )
    project.snakemolt("restore")
    project.commit()
    command_output = project.snakemolt("diff", "kid", "other").stdout
    assert "Added rules (kid | other):" in command_output and "No differences" not in command_output
    assert "  extra_kid: added | (none)" in command_output and "  extra_other: (none) | added" in command_output
    for analysis_name in ("kid", "other"):
        project.snakemake(analysis_name, "results/extra.txt")
    command_output = project.snakemolt("diff", "--recorded", "kid", "other").stdout
    assert "  extra_kid: added | (none)" in command_output and "No differences" not in command_output
    command_output = project.snakemolt(
        "diff", "results/kid/results/extra.txt", "results/other/results/extra.txt"
    ).stdout
    assert (
        "Producing rule (" in command_output
        and "extra_kid | extra_other" in command_output
        and "No differences" not in command_output
    )


def test_run_reading_an_ignored_file_is_recorded_as_dirty(example):
    # A rule file Git ignores is in no commit: a clone of the recorded commit would run differently.
    project = example
    project.snakemolt("new", "base")
    project.commit()
    project.append(".git/info/exclude", "workflow/rules/base.smk\n")
    project.write(
        "workflow/rules/base.smk",
        "#: @module: b\n\n#: @summary: x\n"
        "use rule stats_top_words as stats_top_words_base with:\n    params:\n        n=2\n",
    )
    command_result = project.snakemake("base")
    assert "workflow/rules/base.smk is ignored by Git" in command_result.stderr
    run_record = project.run_records("base")[-1]
    assert run_record["git"]["dirty"] and run_record["git"]["ignored_inputs"] == ["workflow/rules/base.smk"]
    patch = project.read(f"results/base/.runs/{run_record['git']['patch']}")
    assert "stats_top_words_base" in patch
    assert "+ uncommitted changes" in project.snakemolt("trace", f"results/base/{TOP_WORDS_OUTPUT}").stdout
    command_result = project.snakemolt("derive", "base", "kid", check=False)
    assert command_result.returncode == 2 and "workflow/rules/base.smk" in command_result.stderr


def test_delete_refuses_changes_git_does_not_show(example):
    project = example
    project.snakemolt("new", "a")
    project.commit()
    project.git("update-index", "--assume-unchanged", "config/a.yaml")
    project.append("config/a.yaml", "stats: {top_n: 9}\n")
    assert project.git("status", "--porcelain") == ""
    command_result = project.snakemolt("delete", "a", check=False)
    assert command_result.returncode == 2 and "config/a.yaml" in command_result.stderr
    assert (project.root / "config/a.yaml").is_file()


def test_new_accepts_a_file_a_negated_pattern_unignores(example):
    project = example
    project.append(".gitignore", "config/*.yaml\n!config/kept.yaml\n")
    project.commit()
    project.snakemolt("new", "kept")
    assert (project.root / "config/kept.yaml").is_file()


def test_older_record_without_added_rules_is_not_compared(example):
    project = example
    project.snakemolt("new", "par")
    project.write(
        "workflow/rules/par.smk",
        "#: @module: par\n\n#: @summary: x\nrule extra_par:\n"
        '    output: "results/extra.txt"\n    shell: "echo p > {output}"\n',
    )
    project.commit()
    project.snakemolt("derive", "par", "kid")
    project.commit()
    for analysis_name in ("par", "kid"):
        project.snakemake(analysis_name, "results/extra.txt")
    record_path = sorted((project.root / "results/par/.runs").glob("*.yaml"))[-1]
    data = yamlio.load(record_path)
    del data["added_rules"]  # as written before added-rule fingerprints
    record_path.write_text(yamlio.dumps(data))
    command_output = project.snakemolt("diff", "--recorded", "par", "kid").stdout
    assert "Added rules" not in command_output and "predates added-rule fingerprints" in command_output


def test_check_flags_analysis_files_git_ignores(example):
    project = example
    project.snakemolt("new", "base")
    project.commit()
    project.append(".git/info/exclude", "workflow/rules/base.smk\n")
    project.write(
        "workflow/rules/base.smk",
        "#: @module: b\n\n#: @summary: x\n"
        "use rule stats_top_words as stats_top_words_base with:\n    params:\n        n=3\n",
    )
    command_result = project.snakemolt("check", check=False)
    assert (
        command_result.returncode == 1
        and "workflow/rules/base.smk: is ignored by Git" in command_result.stdout + command_result.stderr
    )


def test_delete_refuses_an_untracked_link_to_a_committed_file(example):
    project = example
    project.snakemolt("new", "base")
    project.commit()
    os.symlink("base.yaml", project.root / "config/alias.yaml")
    command_result = project.snakemolt("delete", "alias", check=False)
    assert command_result.returncode == 2 and "config/alias.yaml" in command_result.stderr
    assert (project.root / "config/alias.yaml").is_symlink()
    # Once committed, delete removes the symlink cleanly (follow_links=False)
    project.commit()
    project.snakemolt("delete", "alias")
    assert not os.path.lexists(project.root / "config/alias.yaml")


def test_diff_cross_fingerprint_version_and_parenthesized_shell(example):
    project = example
    project.snakemolt("new", "par")
    project.write(
        "workflow/rules/par.smk",
        "#: @module: par\n\n#: @summary: x\n"
        "rule extra_par:\n"
        '    output: "results/extra.txt"\n'
        "    shell:\n"
        "        (\n"
        '"echo red > {output}"\n'
        ")\n",
    )
    project.commit()
    project.snakemolt("derive", "par", "kid")
    project.commit()
    project.snakemolt("freeze", "kid")
    project.commit()
    project.write("workflow/rules/kid.smk", project.read("workflow/rules/kid.smk").replace("red", "blue"))
    project.commit()
    project.snakemake("par", "results/extra.txt")
    project.snakemake("kid", "results/extra.txt")
    assert "added, different text" in project.snakemolt("diff", "par", "kid").stdout
    assert "added, different text" in project.snakemolt("diff", "--recorded", "par", "kid").stdout
    assert (
        "added, different text"
        in project.snakemolt("diff", "results/par/results/extra.txt", "results/kid/results/extra.txt").stdout
    )
    # 1) One unversioned record vs version 2: skips text hashes with predate note
    parent_record_path = sorted((project.root / "results/par/.runs").glob("*.yaml"))[-1]
    child_record_path = sorted((project.root / "results/kid/.runs").glob("*.yaml"))[-1]
    parent_record = yamlio.load(parent_record_path)
    child_record = yamlio.load(child_record_path)
    del parent_record["fingerprint_version"]
    parent_record_path.write_text(yamlio.dumps(parent_record))
    mixed_version_diff = project.snakemolt("diff", "--recorded", "par", "kid").stdout
    assert (
        "predates versioned rule fingerprints" in mixed_version_diff
        and "different text" not in mixed_version_diff
    )
    # 2) Two unversioned records with different hashes: still skips text hashes (no false diff)
    del child_record["fingerprint_version"]
    child_record_path.write_text(yamlio.dumps(child_record))
    unversioned_diff = project.snakemolt("diff", "--recorded", "par", "kid").stdout
    assert "predates versioned rule fingerprints" in unversioned_diff and "different text" not in unversioned_diff
    unversioned_file_diff = project.snakemolt(
        "diff", "results/par/results/extra.txt", "results/kid/results/extra.txt"
    ).stdout
    assert (
        "predates versioned rule fingerprints" in unversioned_file_diff
        and "different text" not in unversioned_file_diff
    )
    # 3) Two explicitly different fingerprint versions (1 vs 2): reports format mismatch
    parent_record["fingerprint_version"] = 1
    child_record["fingerprint_version"] = 2
    parent_record_path.write_text(yamlio.dumps(parent_record))
    child_record_path.write_text(yamlio.dumps(child_record))
    incompatible_version_diff = project.snakemolt("diff", "--recorded", "par", "kid").stdout
    assert (
        "different rule-fingerprint formats (1 vs 2)" in incompatible_version_diff
        and "different text" not in incompatible_version_diff
    )


def test_diff_and_promote_distinguish_bool_from_int(example):
    project = example
    schema_text = project.read("workflow/schemas/config.schema.yaml")
    project.write(
        "workflow/schemas/config.schema.yaml",
        schema_text.replace("properties:\n", "properties:\n  flag: {type: [boolean, integer]}\n", 1),
    )
    project.append("config/defaults.yaml", "flag: 1\n")
    project.snakemolt("new", "par")
    project.commit()
    project.snakemolt("derive", "par", "kid")
    project.append("config/kid.yaml", "flag: true\n")
    project.commit()
    command_output = project.snakemolt("diff", "par", "kid").stdout
    assert "/flag: 1 | true" in command_output
    promotion_output = project.snakemolt("promote", "kid").stdout
    assert "/flag: 1 -> true" in promotion_output
    assert yamlio.load(project.root / "config/par.yaml")["flag"] is True


def test_legacy_interrupted_record_rejected_by_trace_diff_and_reuse(example):
    project = example
    project.snakemolt("new", "par")
    project.commit()
    project.snakemake("par")
    record_path = sorted((project.root / "results/par/.runs").glob("*.yaml"))[-1]
    data = yamlio.load(record_path)
    # Legacy interrupted record where writers still say state: recorded
    data["outcome"] = "interrupted"
    record_path.write_text(yamlio.dumps(data))
    trace_output = project.snakemolt("trace", "results/par/results/stats/top_words.tsv").stdout
    assert "writer state: unknown" in trace_output and "the run was killed" in trace_output
    command_result = project.snakemolt(
        "diff",
        "results/par/results/stats/top_words.tsv",
        "results/par/results/stats/top_words.tsv",
        check=False,
    )
    assert command_result.returncode == 2
    command_output = project.snakemolt("derive", "par", "kid", "--copy").stdout
    assert "without a matching run record stay behind" in command_output
    assert not (project.root / "results/kid/results/stats/top_words.tsv").exists()


def test_delete_rechecks_content_when_git_trusts_cached_stat(example):
    project = example
    project.snakemolt("new", "base")
    project.write("config/base.yaml", "stats: {top_n: 1}\n")
    project.commit()
    project.git("config", "core.trustctime", "false")
    path = project.root / "config/base.yaml"
    stamp = (1700000000, 1700000000)
    os.utime(path, stamp)
    project.git("update-index", "--refresh")
    path.write_text("stats: {top_n: 2}\n")
    os.utime(path, stamp)
    assert project.git("status", "--porcelain") == ""
    result = project.snakemolt("delete", "base", check=False)
    assert result.returncode != 0 and "config/base.yaml" in result.stderr
    assert path.read_text() == "stats: {top_n: 2}\n"


def test_numeric_types_survive_recorded_diff_and_promote(example):
    project = example
    path = "workflow/schemas/config.schema.yaml"
    project.write(path, project.read(path).replace("properties:\n", "properties:\n  scale: {type: number}\n", 1))
    project.append("config/defaults.yaml", "scale: 1\n")
    project.snakemolt("new", "par")
    project.commit()
    project.snakemolt("derive", "par", "kid")
    project.append("config/kid.yaml", "scale: 1.0\n")
    project.commit()
    for name in ("par", "kid"):
        project.snakemake(name, TOP_WORDS_OUTPUT)
    for args in [("par", "kid"), ("--recorded", "par", "kid"),
                 (f"results/par/{TOP_WORDS_OUTPUT}", f"results/kid/{TOP_WORDS_OUTPUT}")]:
        assert "/scale: 1 | 1.0" in project.snakemolt("diff", *args).stdout
    assert "/scale: 1 -> 1.0" in project.snakemolt("promote", "kid").stdout
    assert type(yamlio.load(project.root / "config/par.yaml")["scale"]) is float
