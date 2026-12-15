"""Regression tests for the review of the private-script and selective-promotion changes."""

import os

import pytest

from snakemolt import yamlio

pytestmark = pytest.mark.integration

SCRIPT_B = "workflow/analysis_scripts/B/stats_top_words/top_words.py"
SHARED_SCRIPT = "workflow/modules/stats/workflow/scripts/top_words.py"


def chain(p, *names):
    """``chain(p, "A", "B", "C")``: A is new, each next one derives from the previous, committed."""
    p.sm("new", names[0])
    p.commit(f"new {names[0]}")
    for parent, child in zip(names, names[1:]):
        p.sm("derive", parent, child)
        p.commit(f"derive {child}")


def test_script_move_blocks_when_script_reads_key_absent_from_target(example):
    p = example
    # An optional project setting: absent from the defaults, so only analyses that set it have it.
    sc = p.read("workflow/schemas/config.schema.yaml")
    p.write("workflow/schemas/config.schema.yaml",
            sc.replace("properties:\n", "properties:\n  extra_label:\n    type: string\n", 1))
    p.commit("optional setting")
    chain(p, "A", "B", "C")
    p.append("config/C.yaml", "extra_label: C-only\n")
    p.sm("override", "C", "stats_top_words", "--script")
    c_script = "workflow/analysis_scripts/C/stats_top_words/top_words.py"
    p.write(c_script, 'open(snakemake.output.top, "w").write(snakemake.config["extra_label"] + "\\n")\n')
    p.commit("C script reads extra_label")

    r = p.sm("promote", "C", "--script", "stats_top_words", "--preview", check=False)
    assert r.returncode == 2
    assert "/extra_label" in r.stdout and "--config" in r.stdout
    # Selecting the key together lets it through.
    r_ok = p.sm("promote", "C", "--script", "stats_top_words", "--config", "/extra_label", "--preview")
    assert r_ok.returncode == 0


def test_selective_promotion_refuses_uncommitted_edits_of_affected_analyses(example):
    p = example
    chain(p, "A", "B", "C")
    p.sm("derive", "B", "D")
    p.commit("derive D")
    p.append("config/C.yaml", "stats:\n  top_n: 2\n")
    p.commit("C correction")
    # D is a sibling that adopts the promoted value: its uncommitted edit must not be planned against.
    p.append("config/D.yaml", "count:\n  min_length: 3\n")
    r = p.sm("promote", "C", "--config", "/stats/top_n", check=False)
    assert r.returncode == 2 and "config/D.yaml" in r.stderr and "uncommitted" in r.stderr
    p.commit("D edit")
    p.sm("promote", "C", "--config", "/stats/top_n")


def test_evidence_that_disagrees_with_the_derivation_commit_blocks(example):
    p = example
    chain(p, "A", "B", "C")
    p.append("config/A.yaml", "stats:\n  top_n: 7\n")
    p.append("config/C.yaml", "stats:\n  top_n: 2\n")
    p.commit("A and C both change top_n")
    # Real baseline (commit): 5. A stored snapshot claiming 7 would hide A's change.
    lin = yamlio.load(p.root / "config/lineage/C.yaml")
    lin["derived"]["baseline"]["evidence"]["ancestors"]["A"]["config"]["stats"]["top_n"] = 7
    p.write("config/lineage/C.yaml", yamlio.dumps(lin))
    p.commit("inconsistent snapshot")
    r = p.sm("promote", "C", "--to", "A", "--config", "/stats/top_n", "--preview", check=False)
    assert r.returncode == 2 and "disagrees with commit" in r.stdout


def test_metadata_cleanup_does_not_hide_a_private_script_edit(example):
    p = example
    chain(p, "A", "B")
    p.sm("override", "B", "stats_top_words", "--script")
    p.write(SCRIPT_B, 'open(snakemake.output.top, "w").write("V1\\n")\n')
    p.commit("B script v1")
    p.snakemake("B")
    assert p.read("results/B/results/stats/top_words.tsv") == "V1\n"
    p.snakemake("B", "--cleanup-metadata", "results/stats/top_words.tsv")
    # Edit the script but keep its timestamp older than the output.
    f = p.root / SCRIPT_B
    st = f.stat()
    f.write_text('open(snakemake.output.top, "w").write("V2\\n")\n')
    os.utime(f, ns=(st.st_atime_ns, st.st_mtime_ns))
    p.commit("B script v2")
    p.snakemake("B")
    assert p.read("results/B/results/stats/top_words.tsv") == "V2\n"


def test_freeze_copy_keeps_script_mtime_so_nothing_reruns(example):
    p = example
    chain(p, "A", "B", "C")
    p.sm("override", "B", "stats_top_words", "--script")
    p.write(SCRIPT_B, 'open(snakemake.output.top, "w").write("B\\n")\n')
    p.commit("B script")
    p.snakemake("C")
    p.sm("freeze", "C")
    p.commit("freeze C")
    copy = p.root / "workflow/analysis_scripts/C/stats_top_words/top_words.py"
    assert copy.read_bytes() == (p.root / SCRIPT_B).read_bytes()
    assert copy.stat().st_mtime_ns == (p.root / SCRIPT_B).stat().st_mtime_ns
    dry = p.snakemake("C", "-n")
    assert "Nothing to be done" in dry.stdout + dry.stderr


def test_override_script_copies_the_superseding_ancestors_script(example):
    p = example
    chain(p, "A", "B")
    p.sm("override", "B", "stats_top_words")
    p.append("workflow/rules/B.smk", "    params:\n        n=3,\n")
    p.commit("B overrides the rule")
    p.sm("derive", "B", "C")
    p.commit("derive C")
    # C bypasses B's version with @supersedes and owns a private script.
    p.sm("override", "C", "stats_top_words")
    text = p.read("workflow/rules/C.smk").replace(
        "use rule stats_top_words_B as stats_top_words_C with:",
        "#: @supersedes: stats_top_words_B\nuse rule stats_top_words as stats_top_words_C with:",
    )
    p.write("workflow/rules/C.smk", text + "    params:\n        n=1,\n")
    p.sm("override", "C", "stats_top_words", "--script")
    c_script = "workflow/analysis_scripts/C/stats_top_words/top_words.py"
    p.write(c_script, 'open(snakemake.output.top, "w").write("C\\n")\n')
    p.commit("C supersedes and has a private script")
    p.sm("derive", "C", "D")
    p.commit("derive D")
    out = p.sm("override", "D", "stats_top_words", "--script").stdout
    assert "from C:" in out
    assert p.read("workflow/analysis_scripts/D/stats_top_words/top_words.py") == p.read(c_script)


def test_full_promotion_of_legacy_child_uses_git_baseline(example):
    p = example
    chain(p, "A", "B")
    lin = yamlio.load(p.root / "config/lineage/B.yaml")
    lin["derived"]["baseline"].pop("evidence_version")
    lin["derived"]["baseline"].pop("evidence")
    p.write("config/lineage/B.yaml", yamlio.dumps(lin))
    p.sm("override", "B", "stats_top_words", "--script")
    p.write(SCRIPT_B, 'open(snakemake.output.top, "w").write("B\\n")\n')
    p.commit("legacy B with a private script")
    out = p.sm("promote", "B").stdout
    assert "Private scripts copied" in out
    assert "script stats_top_words" in out  # A's impact lists the script change
    a_script = p.root / "workflow/analysis_scripts/A/stats_top_words/top_words.py"
    assert a_script.read_bytes() == (p.root / SCRIPT_B).read_bytes()
    p.commit("promote B")
    assert p.sm("check").returncode == 0


def test_full_promotion_moves_added_rule_script_binding_with_the_rename(example):
    p = example
    chain(p, "A", "B")
    p.write("workflow/scripts/extra.py", 'open(snakemake.output[0], "w").write("shared\\n")\n')
    p.write(
        "workflow/rules/B.smk",
        "#: @module: Rule overrides of analysis B.\n\n#:\n#: @summary: An extra output\n#:\n"
        'rule extra_B:\n    output: "results/extra.txt"\n    script: "../scripts/extra.py"\n',
    )
    p.commit("B adds a rule")
    p.sm("override", "B", "extra_B", "--script")
    p.write("workflow/analysis_scripts/B/extra_B/extra.py", 'open(snakemake.output[0], "w").write("B\\n")\n')
    p.commit("B private script for its added rule")
    out = p.sm("promote", "B").stdout
    assert "extra_B -> extra_A" in out
    manifest = yamlio.load(p.root / "workflow/analysis_scripts/A/manifest.yaml")
    assert set(manifest["bindings"]) == {"extra_A"}
    assert p.read("workflow/analysis_scripts/A/extra_A/extra.py") == 'open(snakemake.output[0], "w").write("B\\n")\n'
    p.commit("promote B")
    assert p.sm("check").returncode == 0


def test_check_flags_sibling_import_added_to_private_copy(example):
    p = example
    chain(p, "A", "B")
    p.sm("override", "B", "stats_top_words", "--script")
    p.write("workflow/modules/stats/workflow/scripts/helpers.py", "X = 1\n")
    p.write(SCRIPT_B, "import helpers\n" + p.read(SHARED_SCRIPT))
    p.commit("B copy imports a helper next to the shared script")
    r = p.sm("check", check=False)
    assert r.returncode != 0 and "helpers" in (r.stdout + r.stderr)
