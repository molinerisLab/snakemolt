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


ALTERNATE = '''#: @module: kid

#: @summary: Count words of the alternate input with a stricter threshold
use rule count_words as count_words_kid with:
    input:
        txt="../../data/alternate/{sample}.txt"
    params:
        min_length=6
'''


def test_override_never_falls_back_to_the_shared_rule(example):
    # ruleorder only prefers the override: without its inputs Snakemake used the shared rule.
    p = example
    p.sm("new", "par")
    p.commit()
    p.sm("derive", "par", "kid")
    p.write("workflow/rules/kid.smk", ALTERNATE)
    p.sm("restore")
    p.commit()
    for present in ((), ("s1",)):
        for s in present:
            p.write(f"data/alternate/{s}.txt", p.read(f"data/{s}.txt"))
        p.commit()
        r = p.snakemake("kid", "-F", check=False)
        assert r.returncode != 0, present
        msg = r.stdout + r.stderr
        missing = "s2" if present else "s1"
        assert "count_words" not in chosen(r), present
        assert "Missing input files for rule count_words_kid" in msg and f"data/alternate/{missing}.txt" in msg
    for s in ("s2", "s3"):
        p.write(f"data/alternate/{s}.txt", p.read(f"data/{s}.txt"))
    p.commit()
    log = p.snakemake("kid", "-F").stderr
    assert log.count("(Rule: count_words_kid)") == 3 and "(Rule: count_words)" not in log
    # the shared rule's name, given on the command line, means the analysis's version
    assert chosen(p.snakemake("kid", "-n", "-R", "count_words")).count("count_words_kid") == 3


def test_rule_reference_resolves_to_the_override(example):
    # input: rules.upstream.output pinned the shared producer, bypassing ruleorder.
    p = example
    p.append("workflow/rules/count.smk", """
rule upstream:
    output: "results/up.txt"
    params: n=3
    shell: "echo {params.n} > {output}"

rule downstream:
    input: rules.upstream.output
    output: "results/down.txt"
    shell: "cp {input} {output}"
""")
    p.sm("new", "par")
    p.commit()
    p.sm("derive", "par", "kid")
    p.write("workflow/rules/kid.smk", "#: @module: kid\n\n#: @summary: n 7\n"
            "use rule upstream as upstream_kid with:\n    params:\n        n=7\n")
    p.sm("restore")
    p.commit()
    p.snakemake("kid", "results/down.txt")
    p.snakemake("par", "results/down.txt")
    assert p.read("results/kid/results/down.txt").strip() == "7"
    assert p.read("results/par/results/down.txt").strip() == "3"


PRODUCER = """
rule upstream:
    output: "results/first.txt"
    params: n=3
    shell: "echo {params.n} > {output}"

rule downstream:
    input: rules.upstream.output
    output: "results/second.txt"
    shell: "cat {input} > {output}"
"""


def override_upstream(p, extra=""):
    p.write("workflow/rules/kid.smk", "#: @module: kid\n\n#: @summary: n 7\n"
            "use rule upstream as upstream_kid with:\n    params:\n        n=7\n" + extra)
    p.sm("restore")
    p.commit()


@pytest.mark.parametrize("reuse", [False, True])
def test_rule_reference_follows_an_override_that_moves_the_output(example, reuse):
    p = example
    p.append("workflow/rules/count.smk", PRODUCER)
    p.sm("new", "par")
    p.commit()
    p.snakemake("par", "results/second.txt")
    p.sm("derive", "par", "kid", *(["--copy"] if reuse else []))
    override_upstream(p, '    output:\n        "results/changed.txt"\n')
    p.snakemake("kid", "-F", "results/second.txt")
    assert p.read("results/kid/results/second.txt").strip() == "7"
    assert p.read("results/par/results/second.txt").strip() == "3"


def test_rule_reference_keeps_the_override_against_a_competing_producer(example):
    p = example
    p.append("workflow/rules/count.smk", PRODUCER + """
rule alternative:
    output: "results/first.txt"
    shell: "echo 11 > {output}"

ruleorder: alternative > upstream
""")
    p.sm("new", "par")
    p.commit()
    p.sm("derive", "par", "kid")
    override_upstream(p)
    p.snakemake("par", "results/second.txt")
    p.snakemake("kid", "results/second.txt")
    assert p.read("results/par/results/second.txt").strip() == "3"
    assert p.read("results/kid/results/second.txt").strip() == "7"


def test_rule_reference_to_an_override_with_other_outputs_is_refused(example):
    p = example
    p.append("workflow/rules/count.smk", PRODUCER)
    p.sm("new", "par")
    p.commit()
    p.sm("derive", "par", "kid")
    override_upstream(p, '    output:\n        "results/x.txt",\n        "results/y.txt"\n')
    r = p.snakemake("kid", "-n", "results/second.txt", check=False)
    assert r.returncode != 0
    out = r.stdout + r.stderr  # Snakemake prints workflow errors to stdout
    assert "Rule 'downstream' takes results/first.txt from rules.upstream.output" in out and "upstream_kid" in out
    assert not (p.root / "results/kid/results/x.txt").exists()


def test_rule_reference_follows_a_moved_output_by_name(example):
    p = example
    p.append("workflow/rules/count.smk", """
rule upstream:
    output: small="results/small.txt", big="results/big.txt"
    params: n=3
    shell: "echo {params.n} > {output.small}; echo 100 > {output.big}"

rule downstream:
    input: rules.upstream.output.small
    output: "results/second.txt"
    shell: "cat {input} > {output}"
""")
    p.sm("new", "par")
    p.commit()
    p.sm("derive", "par", "kid")
    override_upstream(p, '    output:\n        big="results/kid_big.txt",\n        small="results/kid_small.txt"\n')
    p.snakemake("kid", "results/second.txt")
    assert p.read("results/kid/results/second.txt").strip() == "7"
