"""``diff`` of two outputs: the shared rules and input files behind them, and changes it cannot see."""

import os

import pytest

pytestmark = pytest.mark.integration

COUNT_RULE = "workflow/rules/count.smk"
TOP_WORDS = "results/stats/top_words.tsv"
COUNTS = "results/count/s1.counts.tsv"
NOTHING_FOUND = "No differences found in configuration, rules, scripts or input files"


@pytest.fixture
def twins(base):
    """``base``, already run, and ``twin``, a child with the same settings that has not run yet."""
    base.snakemolt("derive", "base", "twin")
    base.commit("twin")
    return base


def change_count_rule(project):
    project.write(COUNT_RULE, project.read(COUNT_RULE).replace(">= m", "> m"))
    project.commit("count rule")


def diff_outputs(project, output=TOP_WORDS):
    return project.snakemolt("diff", f"results/base/{output}", f"results/twin/{output}").stdout


def test_same_origins(twins):
    twins.snakemolt("run", "twin", "-c1")
    shown = diff_outputs(twins)
    assert NOTHING_FOUND in shown and "git diff" not in shown


@pytest.mark.parametrize("output", [COUNTS, TOP_WORDS])
def test_changed_shared_rule(twins, output):
    before = twins.git("rev-parse", "HEAD~1")[:10]
    change_count_rule(twins)
    twins.snakemolt("run", "twin", "-c1")
    shown = diff_outputs(twins, output)
    assert "Rule code:\n  count_words: different\n" in shown
    assert "merge_counts" not in shown and "Input files" not in shown and "No differences" not in shown
    assert f"git diff {before} {twins.git('rev-parse', 'HEAD')[:10]} -- workflow" in shown


def test_changed_shared_rule_behind_an_override(twins):
    twins.snakemolt("override", "twin", "count_words")
    twins.append("workflow/rules/twin.smk", "    params:\n        min_length=1,\n")
    twins.commit("override")
    twins.snakemolt("run", "twin", "-c1")
    shown = diff_outputs(twins)
    assert "count_words: count_words (shared rule) | count_words_twin" in shown and "Rule code" not in shown
    change_count_rule(twins)
    twins.snakemolt("run", "twin", "-c1")
    assert "Rule code:\n  count_words: different\n" in diff_outputs(twins)


def test_changed_input(twins):
    twins.append("data/s1.txt", "snake snake\n")
    twins.commit("input")
    twins.snakemolt("run", "twin", "-c1")
    shown = diff_outputs(twins)
    assert "Input files:\n  data/s1.txt: different content\n" in shown
    assert "s2.txt" not in shown and "Rule code" not in shown and "No differences" not in shown
    assert NOTHING_FOUND in diff_outputs(twins, "results/count/s2.counts.tsv")  # not made from s1


def test_input_and_rule_of_one_side_only(twins):
    twins.append("config/twin.yaml", "samples: [s1, s2]\n")
    twins.write(COUNT_RULE, twins.read(COUNT_RULE) + """

rule sort_words:
    input:
        "../../data/{sample}.txt",
    output:
        "results/sorted/{sample}.txt",
    shell:
        "sort {input} > {output}"
""")
    twins.write(COUNT_RULE, twins.read(COUNT_RULE).replace(
        'txt=config["data_dir"] + "/{sample}.txt"', 'txt="results/sorted/{sample}.txt"'))
    twins.commit("sorted")
    twins.snakemolt("run", "twin", "-c1")
    shown = diff_outputs(twins)
    assert f"  data/s3.txt: only behind base:{TOP_WORDS}\n" in shown
    assert f"  sort_words: only behind twin:{TOP_WORDS}\n" in shown


def test_large_input_has_no_checksum(example):
    """Snakemake records none above 1 MB, so only the time of the file can tell."""
    example.write("data/s1.txt", "the same words again\n" * 60_000)
    example.snakemolt("new", "base")
    example.commit("base")
    example.snakemolt("derive", "base", "twin")
    example.commit("twin")
    example.snakemolt("run", "base", "-c1")
    example.snakemolt("run", "twin", "-c1")
    assert NOTHING_FOUND in (shown := diff_outputs(example)) and "s1.txt" not in shown
    example.append("data/s1.txt", "more\n")
    example.commit("more")
    example.snakemolt("run", "twin", "-c1")
    shown = diff_outputs(example)
    assert "May differ" in shown and "above 1 MB" in shown and "\n  data/s1.txt\n" in shown
    (example.root / "data/s1.txt").unlink()
    assert "\n  data/s1.txt\n" in diff_outputs(example)


def test_intermediate_file_written_again_later(twins):
    twins.snakemolt("run", "twin", "-c1")
    change_count_rule(twins)
    twins.snakemolt("run", "twin", "-c1", COUNTS)
    shown = diff_outputs(twins)
    assert f"twin:{COUNTS} was written again after twin:results/count/all.counts.tsv" in shown
    assert "only behind" not in shown  # what is unknown is not missing
    assert "count_words: different" not in shown  # the table was still made with the old rule


def test_recorded_diff_points_to_changed_shared_files(twins):
    twins.snakemolt("run", "twin", "-c1")
    assert "git diff" not in twins.snakemolt("diff", "--recorded", "base", "twin").stdout
    change_count_rule(twins)
    twins.snakemolt("run", "twin", "-c1")
    shown = twins.snakemolt("diff", "--recorded", "base", "twin").stdout
    assert "Shared files under workflow/ changed between the two commits" in shown and " -- workflow" in shown


def test_reused_output(twins):
    """Its metadata comes along, so the rule and inputs of the original run are compared."""
    twins.git("rm", "-q", "config/twin.yaml", "config/lineage/twin.yaml")
    twins.commit("no twin")
    os.rename(twins.root / "results/twin", twins.root / "results/unused")
    twins.snakemolt("derive", "base", "twin", "--copy")
    twins.commit("twin")
    assert NOTHING_FOUND in diff_outputs(twins)
    twins.append("data/s1.txt", "snake snake\n")
    twins.commit("input")
    assert NOTHING_FOUND in diff_outputs(twins)  # both were made before the change
