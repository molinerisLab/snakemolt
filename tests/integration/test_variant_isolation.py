"""Phase A: characterize current downward inheritance and variant isolation (incl. T01, T02)."""

import pytest

from snakemolt import yamlio
from snakemolt.project import Project
from snakemolt.resolve import resolve

from .conftest import build_reference_tree, snapshot_analysis

pytestmark = pytest.mark.integration

TOP_WORDS_OUTPUT = "results/stats/top_words.tsv"


def test_t01_data_only_delta_in_grandchild_leaves_others_unchanged(ref_tree):
    project = ref_tree
    # No rule or script copies were created by deriving A -> B -> C -> ...
    for name in ("A", "B", "C", "D", "E", "F", "G", "X"):
        assert not (project.root / f"workflow/rules/{name}.smk").exists()
        assert not (project.root / f"workflow/analysis_scripts/{name}").exists()
    # F is frozen, all others remain live (no automatic freeze at derivation).
    project_model = Project(project.root)
    assert resolve(project_model, "F").frozen is True
    for name in ("A", "B", "C", "D", "E", "G", "X"):
        assert resolve(project_model, name).frozen is False

    # Change only C's sample list.
    project.append("config/C.yaml", "samples: [s1]\n")
    project.commit("C: restrict to s1")

    for name in ("A", "B", "C", "D", "E"):
        project.snakemake(name)

    analysis_snapshots = {name: snapshot_analysis(project, name) for name in ("A", "B", "C", "D", "E")}
    assert analysis_snapshots["C"]["origins"]["/samples"] == "analysis:C"
    assert analysis_snapshots["C"]["origins"]["/stats/top_n"] == "defaults"
    assert (
        analysis_snapshots["C"]["outputs"][TOP_WORDS_OUTPUT]
        != analysis_snapshots["A"]["outputs"][TOP_WORDS_OUTPUT]
    )
    for name in ("B", "D", "E"):
        assert (
            analysis_snapshots[name]["outputs"][TOP_WORDS_OUTPUT]
            == analysis_snapshots["A"]["outputs"][TOP_WORDS_OUTPUT]
        )

    # Separate working directories exist; no rule file was created for C.
    assert not (project.root / "workflow/rules/C.smk").exists()
    assert (project.root / "results/C" / TOP_WORDS_OUTPUT).resolve() != (
        project.root / "results/B" / TOP_WORDS_OUTPUT
    ).resolve()


def test_t02_parent_rule_edit_and_competing_overrides_in_grandchild(example):
    project = build_reference_tree(example, b_changes=False)
    # Run A, B, C, E once.
    for name in ("A", "B", "C", "E"):
        project.snakemake(name)
    a_before = project.read(f"results/A/{TOP_WORDS_OUTPUT}")
    e_before = project.read(f"results/E/{TOP_WORDS_OUTPUT}")

    # Override count_words in B after C exists (min_length=4).
    parent_override_output = project.snakemolt("override", "B", "count_words").stdout
    assert "workflow/rules/B.smk" in parent_override_output
    assert "shared rule 'count_words'" in parent_override_output
    project.append("workflow/rules/B.smk", "    params:\n        min_length=4,\n")
    project.commit("B: override count_words")

    # Override stats_top_words in C to keep top 2; also override count_words extending B's newest version.
    child_override_output = project.snakemolt("override", "C", "count_words").stdout
    assert "workflow/rules/C.smk" in child_override_output
    assert "use rule count_words_B as count_words_C with:" in child_override_output
    assert "count_words_B" in child_override_output
    project.append("workflow/rules/C.smk", '    message: "counting for C"\n')
    project.snakemolt("override", "C", "stats_top_words")
    project.append("workflow/rules/C.smk", "    params:\n        n=2,\n")
    project.commit("C: extend B's count_words and set top_words n=2")

    project.snakemake("C")
    c_lines = project.read(f"results/C/{TOP_WORDS_OUTPUT}").splitlines()
    assert len(c_lines) == 3  # header + 2
    assert c_lines[1].startswith("skin\t")  # inherited B's min_length=4 filter!

    # A and E are untouched and need no rerun.
    for name, before in (("A", a_before), ("E", e_before)):
        command_result = project.snakemake(name, "-n")
        assert "Nothing to be done" in command_result.stdout + command_result.stderr
        assert project.read(f"results/{name}/{TOP_WORDS_OUTPUT}") == before
    # F (frozen before B's override) does not see B's override.
    assert "count_words_B" not in snapshot_analysis(project, "F")["versions"].get("count_words", [])

    # Competing override in D extending shared count_words directly is reported.
    project.write(
        "workflow/rules/D.smk",
        "#: @module: D\n\nuse rule count_words as count_words_D with:\n    params:\n        min_length=5,\n",
    )
    project.commit("D: competing override")
    failed_check = project.snakemolt("check", check=False)
    assert failed_check.returncode == 1
    assert "Competing overrides of rule 'count_words'" in failed_check.stdout + failed_check.stderr

    # Adding @supersedes: count_words_B resolves it explicitly.
    project.write(
        "workflow/rules/D.smk",
        "#: @module: D\n\n#: @supersedes: count_words_B\n"
        "use rule count_words as count_words_D with:\n    params:\n        min_length=5,\n",
    )
    project.commit("D: supersede B")
    assert project.snakemolt("check").returncode == 0
    assert yamlio.load(project.root / "config/C.yaml")["parent"] == "B"
