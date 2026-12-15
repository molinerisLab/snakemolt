"""Phase A: characterize current downward inheritance and variant isolation (incl. T01, T02)."""

import pytest

from snakemolt import yamlio
from snakemolt.project import Project
from snakemolt.resolve import resolve

from .conftest import build_reference_tree, snapshot_analysis

pytestmark = pytest.mark.integration

TOP = "results/stats/top_words.tsv"


def test_t01_data_only_delta_in_grandchild_leaves_others_unchanged(ref_tree):
    p = ref_tree
    # No rule or script copies were created by deriving A -> B -> C -> ...
    for name in ("A", "B", "C", "D", "E", "F", "G", "X"):
        assert not (p.root / f"workflow/rules/{name}.smk").exists()
        assert not (p.root / f"workflow/analysis_scripts/{name}").exists()
    # F is frozen, all others remain live (no automatic freeze at derivation).
    proj = Project(p.root)
    assert resolve(proj, "F").frozen is True
    for name in ("A", "B", "C", "D", "E", "G", "X"):
        assert resolve(proj, name).frozen is False

    # Change only C's sample list.
    p.append("config/C.yaml", "samples: [s1]\n")
    p.commit("C: restrict to s1")

    for name in ("A", "B", "C", "D", "E"):
        p.snakemake(name)

    snaps = {name: snapshot_analysis(p, name) for name in ("A", "B", "C", "D", "E")}
    assert snaps["C"]["origins"]["/samples"] == "analysis:C"
    assert snaps["C"]["origins"]["/stats/top_n"] == "defaults"
    assert snaps["C"]["outputs"][TOP] != snaps["A"]["outputs"][TOP]
    for name in ("B", "D", "E"):
        assert snaps[name]["outputs"][TOP] == snaps["A"]["outputs"][TOP]

    # Separate working directories exist; no rule file was created for C.
    assert not (p.root / "workflow/rules/C.smk").exists()
    assert (p.root / "results/C" / TOP).resolve() != (p.root / "results/B" / TOP).resolve()


def test_t02_parent_rule_edit_and_competing_overrides_in_grandchild(example):
    p = build_reference_tree(example, b_changes=False)
    # Run A, B, C, E once.
    for name in ("A", "B", "C", "E"):
        p.snakemake(name)
    a_before = p.read(f"results/A/{TOP}")
    e_before = p.read(f"results/E/{TOP}")

    # Override count_words in B after C exists (min_length=4).
    out_b = p.sm("override", "B", "count_words").stdout
    assert "workflow/rules/B.smk" in out_b
    assert "shared rule 'count_words'" in out_b
    p.append("workflow/rules/B.smk", "    params:\n        min_length=4,\n")
    p.commit("B: override count_words")

    # Override stats_top_words in C to keep top 2; also override count_words extending B's newest version.
    out_c = p.sm("override", "C", "count_words").stdout
    assert "workflow/rules/C.smk" in out_c
    assert "use rule count_words_B as count_words_C with:" in out_c
    assert "count_words_B" in out_c
    p.append("workflow/rules/C.smk", '    message: "counting for C"\n')
    p.sm("override", "C", "stats_top_words")
    p.append("workflow/rules/C.smk", "    params:\n        n=2,\n")
    p.commit("C: extend B's count_words and set top_words n=2")

    p.snakemake("C")
    c_lines = p.read(f"results/C/{TOP}").splitlines()
    assert len(c_lines) == 3  # header + 2
    assert c_lines[1].startswith("skin\t")  # inherited B's min_length=4 filter!

    # A and E are untouched and need no rerun.
    for name, before in (("A", a_before), ("E", e_before)):
        r = p.snakemake(name, "-n")
        assert "Nothing to be done" in r.stdout + r.stderr
        assert p.read(f"results/{name}/{TOP}") == before
    # F (frozen before B's override) does not see B's override.
    assert "count_words_B" not in snapshot_analysis(p, "F")["versions"].get("count_words", [])

    # Competing override in D extending shared count_words directly is reported.
    p.write(
        "workflow/rules/D.smk",
        "#: @module: D\n\nuse rule count_words as count_words_D with:\n    params:\n        min_length=5,\n",
    )
    p.commit("D: competing override")
    r_bad = p.sm("check", check=False)
    assert r_bad.returncode == 1
    assert "Competing overrides of rule 'count_words'" in r_bad.stdout + r_bad.stderr

    # Adding @supersedes: count_words_B resolves it explicitly.
    p.write(
        "workflow/rules/D.smk",
        "#: @module: D\n\n#: @supersedes: count_words_B\n"
        "use rule count_words as count_words_D with:\n    params:\n        min_length=5,\n",
    )
    p.commit("D: supersede B")
    assert p.sm("check").returncode == 0
    assert yamlio.load(p.root / "config/C.yaml")["parent"] == "B"
