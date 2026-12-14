import pytest

pytestmark = pytest.mark.integration


def chosen(r):
    return [l.split()[1].rstrip(":") for l in (r.stdout + r.stderr).splitlines() if l.startswith("rule ")]


def test_override_chain_and_competing_override(example):
    p = example
    p.sm("new", "par")
    p.commit()
    p.sm("derive", "par", "kid")
    p.commit()
    # the child overrides a module rule
    out = p.sm("override", "kid", "stats_top_words").stdout
    assert "use rule stats_top_words as stats_top_words_kid" in out
    p.append("workflow/rules/kid.smk", "    params:\n        n=1\n")
    p.commit()
    assert (p.root / "results/kid/modifications.smk").is_symlink()
    p.snakemake("kid")
    assert len(p.read("results/kid/results/stats/top_words.tsv").splitlines()) == 2
    assert "stats_top_words_kid" in chosen(p.snakemake("kid", "-n", "--forceall"))

    # the parent later overrides the same rule: the child must stop, the parent runs
    p.sm("override", "par", "stats_top_words")
    p.append("workflow/rules/par.smk", "    params:\n        n=3\n")
    p.commit()
    assert "stats_top_words_par" in chosen(p.snakemake("par", "-n", "--forceall"))
    r = p.snakemake("kid", "-n", check=False)
    assert r.returncode != 0
    msg = r.stdout + r.stderr
    assert "Competing overrides of rule 'stats_top_words'" in msg and "stats_top_words_par" in msg

    # resolve by rebasing the child's override on the parent's version
    text = p.read("workflow/rules/kid.smk").replace(
        "use rule stats_top_words as stats_top_words_kid", "use rule stats_top_words_par as stats_top_words_kid")
    p.write("workflow/rules/kid.smk", text)
    p.commit()
    assert "stats_top_words_kid" in chosen(p.snakemake("kid", "-n", "--forceall"))
    # override stub on top of the chain extends the newest version
    p.sm("derive", "kid", "grandkid")
    p.commit()
    assert "use rule stats_top_words_kid as stats_top_words_grandkid" in p.sm("override", "grandkid", "stats_top_words").stdout


def test_handler_in_rule_file_is_refused(example):
    p = example
    p.sm("new", "a")
    p.write("workflow/rules/a.smk", "onstart:\n    print('hi')\n")
    p.commit()
    r = p.snakemake("a", "-n", check=False)
    assert r.returncode != 0 and "'onstart:' is not allowed" in r.stdout + r.stderr


def test_override_checks_ancestor_files_not_its_own(example):
    p = example
    p.sm("new", "par")
    p.commit()
    p.sm("derive", "par", "kid")
    p.commit()
    # two stubs in a row: the first one is still uncommitted when the second is added
    p.sm("override", "kid", "stats_top_words")
    p.sm("override", "kid", "merge_counts")
    text = p.read("workflow/rules/kid.smk")
    assert "as stats_top_words_kid" in text and "as merge_counts_kid" in text

    # an uncommitted version in the parent's file must not become the stub's base
    p.commit()
    p.sm("override", "par", "count_words")
    r = p.sm("override", "kid", "count_words", check=False)
    assert r.returncode == 2
    assert "workflow/rules/par.smk" in r.stderr and "newest committed version" in r.stderr
    assert "count_words_kid" not in p.read("workflow/rules/kid.smk")
    p.commit()
    assert "use rule count_words_par as count_words_kid" in p.sm("override", "kid", "count_words").stdout
