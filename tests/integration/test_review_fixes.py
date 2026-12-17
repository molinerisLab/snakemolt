"""Regression tests for the review of the private-script and selective-promotion changes."""

import os

import pytest

from snakemolt import yamlio

pytestmark = pytest.mark.integration

PRIVATE_SCRIPT_B = "workflow/analysis_scripts/B/stats_top_words/top_words.py"
SHARED_SCRIPT = "workflow/modules/stats/workflow/scripts/top_words.py"


def create_analysis_chain(project, *names):
    """``chain(p, "A", "B", "C")``: A is new, each next one derives from the previous, committed."""
    project.snakemolt("new", names[0])
    project.commit(f"new {names[0]}")
    for parent, child in zip(names, names[1:]):
        project.snakemolt("derive", parent, child)
        project.commit(f"derive {child}")


def test_script_move_blocks_when_script_reads_key_absent_from_target(example):
    project = example
    # An optional project setting: absent from the defaults, so only analyses that set it have it.
    schema_text = project.read("workflow/schemas/config.schema.yaml")
    project.write(
        "workflow/schemas/config.schema.yaml",
        schema_text.replace("properties:\n", "properties:\n  extra_label:\n    type: string\n", 1),
    )
    project.commit("optional setting")
    create_analysis_chain(project, "A", "B", "C")
    project.append("config/C.yaml", "extra_label: C-only\n")
    project.snakemolt("override", "C", "stats_top_words", "--script")
    c_script = "workflow/analysis_scripts/C/stats_top_words/top_words.py"
    project.write(c_script, 'open(snakemake.output.top, "w").write(snakemake.config["extra_label"] + "\\n")\n')
    project.commit("C script reads extra_label")

    command_result = project.snakemolt("promote", "C", "--script", "stats_top_words", "--preview", check=False)
    assert command_result.returncode == 2
    assert "/extra_label" in command_result.stdout and "--config" in command_result.stdout
    # Selecting the key together lets it through.
    successful_promotion = project.snakemolt(
        "promote", "C", "--script", "stats_top_words", "--config", "/extra_label", "--preview"
    )
    assert successful_promotion.returncode == 0


def test_selective_promotion_refuses_uncommitted_edits_of_affected_analyses(example):
    project = example
    create_analysis_chain(project, "A", "B", "C")
    project.snakemolt("derive", "B", "D")
    project.commit("derive D")
    project.append("config/C.yaml", "stats:\n  top_n: 2\n")
    project.commit("C correction")
    # D is a sibling that adopts the promoted value: its uncommitted edit must not be planned against.
    project.append("config/D.yaml", "count:\n  min_length: 3\n")
    command_result = project.snakemolt("promote", "C", "--config", "/stats/top_n", check=False)
    assert (
        command_result.returncode == 2
        and "config/D.yaml" in command_result.stderr
        and "uncommitted" in command_result.stderr
    )
    project.commit("D edit")
    project.snakemolt("promote", "C", "--config", "/stats/top_n")


def test_evidence_that_disagrees_with_the_derivation_commit_blocks(example):
    project = example
    create_analysis_chain(project, "A", "B", "C")
    project.append("config/A.yaml", "stats:\n  top_n: 7\n")
    project.append("config/C.yaml", "stats:\n  top_n: 2\n")
    project.commit("A and C both change top_n")
    # Real baseline (commit): 5. A stored snapshot claiming 7 would hide A's change.
    lineage_data = yamlio.load(project.root / "config/lineage/C.yaml")
    lineage_data["derived"]["baseline"]["evidence"]["ancestors"]["A"]["config"]["stats"]["top_n"] = 7
    project.write("config/lineage/C.yaml", yamlio.dumps(lineage_data))
    project.commit("inconsistent snapshot")
    command_result = project.snakemolt(
        "promote", "C", "--to", "A", "--config", "/stats/top_n", "--preview", check=False
    )
    assert command_result.returncode == 2 and "disagrees with commit" in command_result.stdout


def test_metadata_cleanup_does_not_hide_a_private_script_edit(example):
    project = example
    create_analysis_chain(project, "A", "B")
    project.snakemolt("override", "B", "stats_top_words", "--script")
    project.write(PRIVATE_SCRIPT_B, 'open(snakemake.output.top, "w").write("V1\\n")\n')
    project.commit("B script v1")
    project.snakemake("B")
    assert project.read("results/B/results/stats/top_words.tsv") == "V1\n"
    project.snakemake("B", "--cleanup-metadata", "results/stats/top_words.tsv")
    # Edit the script but keep its timestamp older than the output.
    script_path = project.root / PRIVATE_SCRIPT_B
    script_stat = script_path.stat()
    script_path.write_text('open(snakemake.output.top, "w").write("V2\\n")\n')
    os.utime(script_path, ns=(script_stat.st_atime_ns, script_stat.st_mtime_ns))
    project.commit("B script v2")
    project.snakemake("B")
    assert project.read("results/B/results/stats/top_words.tsv") == "V2\n"


def test_freeze_copy_keeps_script_mtime_so_nothing_reruns(example):
    project = example
    create_analysis_chain(project, "A", "B", "C")
    project.snakemolt("override", "B", "stats_top_words", "--script")
    project.write(PRIVATE_SCRIPT_B, 'open(snakemake.output.top, "w").write("B\\n")\n')
    project.commit("B script")
    project.snakemake("C")
    project.snakemolt("freeze", "C")
    project.commit("freeze C")
    copied_script = project.root / "workflow/analysis_scripts/C/stats_top_words/top_words.py"
    assert copied_script.read_bytes() == (project.root / PRIVATE_SCRIPT_B).read_bytes()
    assert copied_script.stat().st_mtime_ns == (project.root / PRIVATE_SCRIPT_B).stat().st_mtime_ns
    dry_run = project.snakemake("C", "-n")
    assert "Nothing to be done" in dry_run.stdout + dry_run.stderr


def test_override_script_copies_the_superseding_ancestors_script(example):
    project = example
    create_analysis_chain(project, "A", "B")
    project.snakemolt("override", "B", "stats_top_words")
    project.append("workflow/rules/B.smk", "    params:\n        n=3,\n")
    project.commit("B overrides the rule")
    project.snakemolt("derive", "B", "C")
    project.commit("derive C")
    # C bypasses B's version with @supersedes and owns a private script.
    project.snakemolt("override", "C", "stats_top_words")
    text = project.read("workflow/rules/C.smk").replace(
        "use rule stats_top_words_B as stats_top_words_C with:",
        "#: @supersedes: stats_top_words_B\nuse rule stats_top_words as stats_top_words_C with:",
    )
    project.write("workflow/rules/C.smk", text + "    params:\n        n=1,\n")
    project.snakemolt("override", "C", "stats_top_words", "--script")
    c_script = "workflow/analysis_scripts/C/stats_top_words/top_words.py"
    project.write(c_script, 'open(snakemake.output.top, "w").write("C\\n")\n')
    project.commit("C supersedes and has a private script")
    project.snakemolt("derive", "C", "D")
    project.commit("derive D")
    command_output = project.snakemolt("override", "D", "stats_top_words", "--script").stdout
    assert "from C:" in command_output
    assert project.read("workflow/analysis_scripts/D/stats_top_words/top_words.py") == project.read(c_script)


def test_full_promotion_of_legacy_child_uses_git_baseline(example):
    project = example
    create_analysis_chain(project, "A", "B")
    lineage_data = yamlio.load(project.root / "config/lineage/B.yaml")
    lineage_data["derived"]["baseline"].pop("evidence_version")
    lineage_data["derived"]["baseline"].pop("evidence")
    project.write("config/lineage/B.yaml", yamlio.dumps(lineage_data))
    project.snakemolt("override", "B", "stats_top_words", "--script")
    project.write(PRIVATE_SCRIPT_B, 'open(snakemake.output.top, "w").write("B\\n")\n')
    project.commit("legacy B with a private script")
    command_output = project.snakemolt("promote", "B").stdout
    assert "Private scripts copied" in command_output
    assert "script stats_top_words" in command_output  # A's impact lists the script change
    a_script = project.root / "workflow/analysis_scripts/A/stats_top_words/top_words.py"
    assert a_script.read_bytes() == (project.root / PRIVATE_SCRIPT_B).read_bytes()
    project.commit("promote B")
    assert project.snakemolt("check").returncode == 0


def test_full_promotion_moves_added_rule_script_binding_with_the_rename(example):
    project = example
    create_analysis_chain(project, "A", "B")
    project.write("workflow/scripts/extra.py", 'open(snakemake.output[0], "w").write("shared\\n")\n')
    project.write(
        "workflow/rules/B.smk",
        "#: @module: Rule overrides of analysis B.\n\n#:\n#: @summary: An extra output\n#:\n"
        'rule extra_B:\n    output: "results/extra.txt"\n    script: "../scripts/extra.py"\n',
    )
    project.commit("B adds a rule")
    project.snakemolt("override", "B", "extra_B", "--script")
    project.write("workflow/analysis_scripts/B/extra_B/extra.py", 'open(snakemake.output[0], "w").write("B\\n")\n')
    project.commit("B private script for its added rule")
    command_output = project.snakemolt("promote", "B").stdout
    assert "extra_B -> extra_A" in command_output
    manifest = yamlio.load(project.root / "workflow/analysis_scripts/A/manifest.yaml")
    assert set(manifest["bindings"]) == {"extra_A"}
    assert (
        project.read("workflow/analysis_scripts/A/extra_A/extra.py")
        == 'open(snakemake.output[0], "w").write("B\\n")\n'
    )
    project.commit("promote B")
    assert project.snakemolt("check").returncode == 0


def test_check_flags_sibling_import_added_to_private_copy(example):
    project = example
    create_analysis_chain(project, "A", "B")
    project.snakemolt("override", "B", "stats_top_words", "--script")
    project.write("workflow/modules/stats/workflow/scripts/helpers.py", "X = 1\n")
    project.write(PRIVATE_SCRIPT_B, "import helpers\n" + project.read(SHARED_SCRIPT))
    project.commit("B copy imports a helper next to the shared script")
    command_result = project.snakemolt("check", check=False)
    assert command_result.returncode != 0 and "helpers" in (command_result.stdout + command_result.stderr)
