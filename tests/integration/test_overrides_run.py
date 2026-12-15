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


@pytest.mark.parametrize("kind,out_block", [
    ("swap", '        a="results/b.txt",\n        b="results/a.txt",\n'),
    ("shift", '        a="results/b.txt",\n        b="results/c.txt",\n'),
])
def test_rule_reference_swap_and_shift_rebind(example, kind, out_block):
    p = example
    p.append("workflow/rules/count.smk", """
rule make_pair:
    output:
        a="results/a.txt",
        b="results/b.txt",
    shell: "echo A > {output.a}; echo B > {output.b}"

rule join_pair:
    input:
        a=rules.make_pair.output.a,
        b=rules.make_pair.output.b,
    output: "results/joined.txt"
    shell: "paste {input.a} {input.b} > {output}"
""")
    p.sm("new", "par")
    p.commit()
    p.sm("derive", "par", "kid")
    p.write("workflow/rules/kid.smk", "#: @module: kid\n\n#: @summary: move pair\n"
            "use rule make_pair as make_pair_kid with:\n    output:\n" + out_block)
    p.sm("restore")
    p.commit()
    p.snakemake("kid", "results/joined.txt")
    assert p.read("results/kid/results/joined.txt").strip() == "A\tB"


def test_rule_reference_named_expand_rebind(example):
    p = example
    p.append("workflow/rules/count.smk", """
rule make_many:
    output:
        xs=expand("results/m/{s}.txt", s=["s1", "s2"]),
        extra="results/m/extra.txt",
    shell: "for f in {output}; do echo ok > $f; done"

rule use_many:
    input:
        xs=rules.make_many.output.xs,
    output: "results/used.txt"
    shell: "cat {input.xs} > {output}"
""")
    p.sm("new", "par")
    p.commit()
    p.sm("derive", "par", "kid")
    p.write(
        "workflow/rules/kid.smk",
        "#: @module: kid\n\n#: @summary: move expand\n"
        "use rule make_many as make_many_kid with:\n"
        "    output:\n"
        '        xs=expand("results/m2/{s}.txt", s=["s1", "s2"]),\n'
        '        extra="results/m2/extra.txt",\n'
        '        bonus="results/m2/bonus.txt",\n',
    )
    p.sm("restore")
    p.commit()
    p.snakemake("kid", "results/used.txt")
    assert p.read("results/kid/results/used.txt").splitlines() == ["ok", "ok"]
    assert (p.root / "results/kid/results/m2/s1.txt").is_file()


def test_conditional_override_off_keeps_shared_rule_and_reference(example):
    p = example
    p.append("workflow/rules/count.smk", PRODUCER)
    p.sm("new", "par")
    p.commit()
    p.sm("derive", "par", "kid")
    p.write(
        "workflow/rules/kid.smk",
        "#: @module: kid\n\n"
        "if config['count']['min_length'] > 2:\n"
        "    #: @summary: conditional override\n"
        "    use rule upstream as upstream_kid with:\n"
        "        params:\n"
        "            n=7\n",
    )
    p.sm("restore")
    p.commit()
    # min_length is 1 (condition False): shared rule stays active and rules.upstream.output works
    p.snakemake("kid", "results/second.txt")
    assert p.read("results/kid/results/second.txt").strip() == "3"
    # Turning condition True activates upstream_kid
    p.append("config/kid.yaml", "count: {min_length: 4}\n")
    p.commit()
    p.snakemake("kid", "results/second.txt")
    assert p.read("results/kid/results/second.txt").strip() == "7"


def test_override_rebinds_input_function_and_moved_checkpoint(example):
    p = example
    p.append("workflow/rules/count.smk", """
rule src_fn:
    output: "results/src.txt"
    params: v="shared"
    shell: "echo {params.v} > {output}"

rule use_fn:
    input: lambda wc: rules.src_fn.output
    output: "results/fn_out.txt"
    shell: "cat {input} > {output}"

checkpoint mk_cp:
    output: "results/cp.txt"
    params: v="cp_shared"
    shell: "echo {params.v} > {output}"

rule use_cp:
    input: lambda wc: checkpoints.mk_cp.get().output[0]
    output: "results/cp_out.txt"
    shell: "cat {input} > {output}"
""")
    p.sm("new", "par")
    p.commit()
    p.sm("derive", "par", "kid")
    p.write(
        "workflow/rules/kid.smk",
        "#: @module: kid\n\n"
        "#: @summary: move src_fn\n"
        "use rule src_fn as src_fn_kid with:\n"
        '    output: "results/src_moved.txt"\n'
        '    params: v="override"\n\n'
        "#: @summary: move checkpoint\n"
        "use rule mk_cp as mk_cp_kid with:\n"
        '    output: "results/cp_moved.txt"\n'
        '    params: v="cp_override"\n',
    )
    p.sm("restore")
    p.commit()
    p.snakemake("kid", "results/fn_out.txt", "results/cp_out.txt")
    assert p.read("results/kid/results/fn_out.txt").strip() == "override"
    assert p.read("results/kid/results/cp_out.txt").strip() == "cp_override"


@pytest.mark.parametrize("xs", [["one", "two", "three"], ["one"]])
def test_named_multifile_collection_rebinds_growth_and_shrinkage(example, xs):
    p = example
    p.append("workflow/rules/count.smk", """
rule up:
    output: pieces=expand("results/{x}.txt", x=["one", "two"])
    shell: "for f in {output}; do echo $f > $f; done"

rule down_named:
    input: ps=rules.up.output.pieces
    output: "results/named.txt"
    shell: "cat {input.ps} > {output}"

rule down_pos:
    input: rules.up.output.pieces
    output: "results/pos.txt"
    shell: "cat {input} > {output}"

rule down_fn:
    input: lambda wc: rules.up.output.pieces
    output: "results/fn.txt"
    shell: "cat {input} > {output}"
""")
    p.sm("new", "par")
    p.commit()
    p.sm("derive", "par", "kid")
    p.write(
        "workflow/rules/kid.smk",
        "#: @module: kid\n\n#: @summary: resize pieces\n"
        "use rule up as up_kid with:\n"
        f'    output: pieces=expand("results/{{x}}.txt", x={xs!r})\n',
    )
    p.sm("restore")
    p.commit()
    p.snakemake("kid", "results/named.txt", "results/pos.txt", "results/fn.txt")
    expected = [f"results/{x}.txt" for x in xs]
    assert p.read("results/kid/results/named.txt").splitlines() == expected
    assert p.read("results/kid/results/pos.txt").splitlines() == expected
    assert p.read("results/kid/results/fn.txt").splitlines() == expected


@pytest.mark.parametrize("consumer_input", [
    "ps=rules.up.output.pieces[:2]",
    "first=rules.up.output.pieces[0]",
    "rules.up.output.pieces[0], rules.up.output.pieces[1]",
])
def test_ambiguous_resized_multifile_reference_is_refused(example, consumer_input):
    p = example
    p.append("workflow/rules/count.smk", f"""
rule up:
    output: pieces=expand("results/{{x}}.txt", x=["one", "two"])
    shell: "for f in {{output}}; do echo $f > $f; done"

rule down:
    input: {consumer_input}
    output: "results/combined.txt"
    shell: "cat {{input}} > {{output}}"

rule limited:
    input: lambda wc: rules.up.output.pieces[:2]
    output: "results/limited.txt"
    shell: "cat {{input}} > {{output}}"
""")
    p.sm("new", "par")
    p.commit()
    p.sm("derive", "par", "kid")
    p.write(
        "workflow/rules/kid.smk",
        "#: @module: kid\n\n#: @summary: grow pieces\n"
        "use rule up as up_kid with:\n"
        '    output: pieces=expand("results/{x}.txt", x=["one", "two", "three"])\n',
    )
    p.sm("restore")
    p.commit()
    # Static bounded slice / indexed selection is refused instead of silently expanding to 3 files
    r = p.snakemake("kid", "-n", "results/combined.txt", check=False)
    assert r.returncode != 0
    out = r.stdout + r.stderr
    assert "changed its length from 2 to 3" in out and "lambda wc: rules.up.output.pieces" in out


def test_bounded_slice_input_function_and_empty_collection_and_whole_output(example):
    p = example
    p.append("workflow/rules/count.smk", """
rule up_empty:
    output:
        anchor="results/e/anchor.txt",
        pieces=expand("results/e/{x}.txt", x=[]),
    shell: "for f in {output}; do echo $f > $f; done"

rule down_empty:
    input: ps=rules.up_empty.output.pieces
    output: "results/e_out.txt"
    shell: "cat {input.ps} > {output}"

rule down_limited:
    input: lambda wc: rules.up_empty.output.pieces[:2]
    output: "results/e_limited.txt"
    shell: "cat {input} > {output}"

rule up_multi:
    output:
        a="results/m/a.txt",
        b="results/m/b.txt",
    shell: "for f in {output}; do echo $f > $f; done"

rule down_whole:
    input: ps=rules.up_multi.output
    output: "results/m_whole.txt"
    shell: "cat {input.ps} > {output}"
""")
    p.sm("new", "par")
    p.commit()
    p.sm("derive", "par", "kid")
    # 1) Originally empty named collection expands cleanly to 3 files
    p.write(
        "workflow/rules/kid.smk",
        "#: @module: kid\n\n#: @summary: expand empty pieces\n"
        "use rule up_empty as up_empty_kid with:\n"
        "    output:\n"
        '        anchor="results/e/anchor.txt",\n'
        '        pieces=expand("results/e/{x}.txt", x=["one", "two", "three"]),\n',
    )
    p.sm("restore")
    p.commit()
    p.snakemake("kid", "results/e_out.txt", "results/e_limited.txt")
    assert p.read("results/kid/results/e_out.txt").splitlines() == [
        "results/e/one.txt", "results/e/two.txt", "results/e/three.txt"
    ]
    assert p.read("results/kid/results/e_limited.txt").splitlines() == [
        "results/e/one.txt", "results/e/two.txt"
    ]
    # 2) Whole-output reference when override adds a third named output 'c' is refused loudly
    p.append(
        "workflow/rules/kid.smk",
        "\n#: @summary: add third output\n"
        "use rule up_multi as up_multi_kid with:\n"
        "    output:\n"
        '        a="results/m/a.txt",\n'
        '        b="results/m/b.txt",\n'
        '        c="results/m/c.txt",\n',
    )
    p.commit()
    r = p.snakemake("kid", "-n", "results/m_whole.txt", check=False)
    assert r.returncode != 0
    out = r.stdout + r.stderr
    assert "changes up_multi's outputs from 2 to 3" in out and "lambda wc: rules.up_multi.output" in out


def test_module_prefix_override_not_double_prefixed(example):
    p = example
    p.write(
        "workflow/modules/prefmod/workflow/Snakefile",
        'rule up:\n'
        '    output:\n'
        '        a="a.txt",\n'
        '        pieces=expand("{x}.txt", x=["one", "two"]),\n'
        '    shell: "for f in {output}; do echo $f > $f; done"\n'
        '\n'
        'rule down:\n'
        '    input:\n'
        '        a=rules.up.output.a,\n'
        '        ps=rules.up.output.pieces,\n'
        '        extra="extra.txt",\n'
        '    output: "down.txt"\n'
        '    shell: "cat {input} > {output}"\n',
    )
    sf = p.read("workflow/Snakefile")
    sf = sf.replace(
        'use rule * from stats as stats_*\n',
        'use rule * from stats as stats_*\n\n'
        'module prefmod:\n'
        '    snakefile: SM.path("modules/prefmod/workflow/Snakefile")\n'
        '    config: config\n'
        '    prefix: "sub"\n\n'
        'use rule * from prefmod as prefmod_*\n',
    )
    p.write("workflow/Snakefile", sf)
    p.sm("new", "par")
    p.commit()
    p.sm("derive", "par", "kid")
    p.write(
        "workflow/rules/kid.smk",
        "#: @module: kid\n\n#: @summary: override module outputs\n"
        "use rule prefmod_up as prefmod_up_kid with:\n"
        "    output:\n"
        '        a="sub/a_new.txt",\n'
        '        pieces=expand("sub/{x}.txt", x=["one", "two", "three"]),\n',
    )
    p.sm("restore")
    p.commit()
    extra = p.root / "results/kid/sub/extra.txt"
    extra.parent.mkdir(parents=True, exist_ok=True)
    extra.write_text("sub/extra.txt\n")
    p.snakemake("kid", "sub/down.txt")
    assert p.read("results/kid/sub/down.txt").splitlines() == [
        "sub/a_new.txt", "sub/one.txt", "sub/two.txt", "sub/three.txt", "sub/extra.txt",
    ]


def test_ancient_wrapped_collection_and_name_directive_and_default_target(example):
    import os

    from snakemolt.layer import _RuleRegistry

    # _RuleRegistry.get must honor aliases (OrderedDict.get skips __missing__)
    reg = _RuleRegistry({"up_kid": "new_rule"}, {"up": "up_kid"})
    assert reg.get("up") == "new_rule" and reg.get("missing", "d") == "d"

    p = example
    p.append("workflow/rules/count.smk", """
rule up_anc:
    output: pieces=expand("results/anc/{x}.txt", x=["one", "two"])
    shell: "for f in {output}; do echo $f > $f; done"

rule down_anc:
    input: ancient(rules.up_anc.output.pieces)
    output: "results/anc_out.txt"
    shell: "cat {input} > {output}"

rule up_anc_empty:
    output:
        anchor="results/ae/anchor.txt",
        pieces=expand("results/ae/{x}.txt", x=[]),
    shell: "for f in {output}; do echo $f > $f; done"

rule down_anc_empty:
    input: ancient(rules.up_anc_empty.output.pieces)
    output: "results/ae_out.txt"
    shell: "cat {input} > {output}"

rule _up_impl:
    name: "up_aliased"
    output: pieces=expand("results/na/{x}.txt", x=["a", "b"])
    shell: "for f in {output}; do echo $f > $f; done"

rule down_aliased:
    input: rules.up_aliased.output.pieces
    output: "results/na_out.txt"
    shell: "cat {input} > {output}"
""")
    p.sm("new", "par")
    p.commit()
    p.sm("derive", "par", "kid")
    p.write(
        "workflow/rules/kid.smk",
        "#: @module: kid\n\n#: @summary: grow ancient pieces\n"
        "use rule up_anc as up_anc_kid with:\n"
        '    output: pieces=expand("results/anc/{x}.txt", x=["one", "two", "three"])\n\n'
        "#: @summary: grow empty ancient pieces\n"
        "use rule up_anc_empty as up_anc_empty_kid with:\n"
        "    output:\n"
        '        anchor="results/ae/anchor.txt",\n'
        '        pieces=expand("results/ae/{x}.txt", x=["x", "y"]),\n\n'
        "#: @summary: grow name-aliased pieces\n"
        "use rule up_aliased as up_aliased_kid with:\n"
        '    output: pieces=expand("results/na/{x}.txt", x=["a", "b", "c"])\n',
    )
    p.sm("restore")
    p.commit()
    p.snakemake("kid", "results/anc_out.txt", "results/ae_out.txt", "results/na_out.txt")
    assert p.read("results/kid/results/anc_out.txt").splitlines() == [
        "results/anc/one.txt", "results/anc/two.txt", "results/anc/three.txt",
    ]
    assert p.read("results/kid/results/ae_out.txt").splitlines() == [
        "results/ae/x.txt", "results/ae/y.txt",
    ]
    assert p.read("results/kid/results/na_out.txt").splitlines() == [
        "results/na/a.txt", "results/na/b.txt", "results/na/c.txt",
    ]
    # Verify ancient() flag was preserved: bumping input mtime does not trigger down_anc rerun
    one = p.root / "results/kid/results/anc/one.txt"
    st = one.stat()
    os.utime(one, (st.st_atime + 60, st.st_mtime + 60))
    assert "down_anc" not in chosen(p.snakemake("kid", "-n", "results/anc_out.txt"))

    # A bounded slice of ancient(...) must still be refused on resize
    p.append("workflow/rules/count.smk", """
rule down_anc_slice:
    input: ancient(rules.up_anc.output.pieces)[:2]
    output: "results/anc_slice.txt"
    shell: "cat {input} > {output}"
""")
    r_slice = p.snakemake("kid", "-n", "results/anc_slice.txt", check=False)
    assert r_slice.returncode != 0 and "changed its length from 2 to 3" in r_slice.stdout + r_slice.stderr


def test_overridden_default_target_updates_and_cleans_temp(example):
    p = example
    sf = p.read("workflow/Snakefile").replace(
        'rule all:\n    input:\n        SM.targets(["results/stats/top_words.tsv"]),\n',
        'rule all:\n'
        '    output:\n'
        '        keep="results/kept.txt",\n'
        '        tmp=temp("results/tmp.txt"),\n'
        '    params: tag="base"\n'
        '    shell: "echo {params.tag} > {output.keep} && echo t > {output.tmp}"\n',
    )
    p.write("workflow/Snakefile", sf)
    p.sm("new", "par")
    p.commit()
    p.sm("derive", "par", "kid")
    p.write(
        "workflow/rules/kid.smk",
        "#: @module: kid\n\n#: @summary: override default target\n"
        "use rule all as all_kid with:\n"
        '    params: tag="kid"\n',
    )
    p.sm("restore")
    p.commit()
    p.snakemake("kid")
    assert p.read("results/kid/results/kept.txt").strip() == "kid"
    assert not (p.root / "results/kid/results/tmp.txt").exists()


def test_rebind_preserves_generator_input_alongside_overridden_rule(example):
    p = example
    p.append("workflow/rules/count.smk", """
rule prod_gen:
    output: "results/pg/old.txt"
    params: tag="prod_old"
    shell: "echo {params.tag} > {output}"

rule cons_gen:
    input: (f"results/pg/{x}.txt" for x in ["g1", "g2"]), rules.prod_gen.output
    output: "results/pg/out.txt"
    shell: "cat {input} > {output}"
""")
    p.sm("new", "par")
    p.commit()
    p.sm("derive", "par", "kid")
    p.write(
        "workflow/rules/kid.smk",
        "#: @module: kid\n\n#: @summary: move prod_gen\n"
        "use rule prod_gen as prod_gen_kid with:\n"
        '    output: "results/pg/new.txt"\n'
        '    params: tag="prod_new"\n',
    )
    p.sm("restore")
    p.commit()
    pg = p.root / "results/kid/results/pg"
    pg.mkdir(parents=True, exist_ok=True)
    (pg / "g1.txt").write_text("g1\n")
    (pg / "g2.txt").write_text("g2\n")
    p.snakemake("kid", "results/pg/out.txt")
    assert p.read("results/kid/results/pg/out.txt").splitlines() == ["g1", "g2", "prod_new"]


def test_extended_checkpoint_override_keeps_intermediate_proxy_name(example):
    p = example
    p.append("workflow/rules/count.smk", """
checkpoint choose:
    output: "results/choose.txt"
    params: v="shared"
    shell: "echo {params.v} > {output}"
""")
    p.sm("new", "base")
    p.write(
        "workflow/rules/base.smk",
        "#: @module: base\n\n"
        "#: @summary: override choose\n"
        "use rule choose as choose_base with:\n"
        '    params: v="base"\n\n'
        "#: @summary: consume choose_base\n"
        "rule use_cp_base:\n"
        "    input: lambda wc: checkpoints.choose_base.get().output[0]\n"
        '    output: "results/use_cp.txt"\n'
        '    shell: "cat {input} > {output}"\n',
    )
    p.commit()
    p.sm("derive", "base", "kid")
    p.write(
        "workflow/rules/kid.smk",
        "#: @module: kid\n\n"
        "#: @summary: extend choose_base\n"
        "use rule choose_base as choose_kid with:\n"
        '    params: v="kid"\n',
    )
    p.sm("restore")
    p.commit()
    p.snakemake("kid", "results/use_cp.txt")
    assert p.read("results/kid/results/use_cp.txt").strip() == "kid"


def test_mutated_ancient_list_and_nested_generator_and_non_output_refs(example):
    p = example
    p.append("workflow/rules/count.smk", """
rule up_mut:
    input: "results/mut/seed.txt"
    output: pieces=expand("results/mut/{x}.txt", x=["one", "two"])
    log: "results/mut/up.log"
    benchmark: "results/mut/up.bench"
    params: tag="base"
    shell: "for f in {output}; do echo $f > $f; done && echo ok > {log}"

picked_app = ancient(rules.up_mut.output.pieces)
picked_app.append("results/mut/extra.txt")
picked_app.append((f"results/mut/{name}.txt" for name in ["g1"]))
picked_rev = ancient(rules.up_mut.output.pieces)
picked_rev.reverse()
picked_pop = ancient(rules.up_mut.output.pieces)
picked_pop.pop()

nested_gen = ((f"results/mut/{a}{b}.txt" for b in ["1", "2"]) for a in ["g"])

rule down_app:
    input: picked_app
    output: "results/mut/app.txt"
    shell: "cat {input} > {output}"

rule down_rev:
    input: picked_rev
    output: "results/mut/rev.txt"
    shell: "cat {input} > {output}"

rule down_pop:
    input: picked_pop
    output: "results/mut/pop.txt"
    shell: "cat {input} > {output}"

rule down_ngen:
    input: nested_gen, rules.up_mut.output.pieces
    output: "results/mut/ngen.txt"
    shell: "cat {input} > {output}"

rule down_non_out:
    input: rules.up_mut.input, rules.up_mut.log, rules.up_mut.benchmark
    output: "results/mut/non_out.txt"
    shell: "cat {input[0]} > {output}"
""")
    p.sm("new", "base")
    p.commit()
    p.sm("derive", "base", "kid")
    p.write(
        "workflow/rules/kid.smk",
        "#: @module: kid\n\n#: @summary: params only\n"
        "use rule up_mut as up_mut_kid with:\n"
        '    params: tag="irrelevant"\n',
    )
    p.sm("restore")
    p.commit()
    md = p.root / "results/kid/results/mut"
    md.mkdir(parents=True, exist_ok=True)
    (md / "seed.txt").write_text("seed\n")
    (md / "extra.txt").write_text("EXTRA\n")
    (md / "g1.txt").write_text("hello\n")
    (md / "g2.txt").write_text("hi\n")
    p.snakemake(
        "kid",
        "results/mut/app.txt",
        "results/mut/rev.txt",
        "results/mut/pop.txt",
        "results/mut/ngen.txt",
        "results/mut/non_out.txt",
    )
    assert p.read("results/kid/results/mut/app.txt").splitlines() == [
        "results/mut/one.txt", "results/mut/two.txt", "EXTRA", "hello",
    ]
    assert p.read("results/kid/results/mut/rev.txt").splitlines() == [
        "results/mut/two.txt", "results/mut/one.txt",
    ]
    assert p.read("results/kid/results/mut/pop.txt").splitlines() == ["results/mut/one.txt"]
    assert p.read("results/kid/results/mut/ngen.txt").splitlines() == [
        "hello", "hi", "results/mut/one.txt", "results/mut/two.txt",
    ]
    assert p.read("results/kid/results/mut/non_out.txt").splitlines() == ["seed"]


def test_static_params_follow_moved_output_in_copied_child(example):
    p = example
    p.append("workflow/rules/count.smk", """
rule up_static:
    output: value="results/first.txt"
    params: n=3
    shell: "echo {params.n} > {output}"

rule read_static:
    input: rules.up_static.output[0]
    params: p=rules.up_static.output[0], group=rules.up_static.output
    output: "results/read.txt"
    shell: "cat {params.p} {params.group[0]} > {output}"

rule just_params:
    params: p=rules.up_static.output.value
    output: "results/path.txt"
    shell: "echo {params.p} > {output}"
""")
    p.sm("new", "base")
    p.commit()
    p.snakemake("base", "results/read.txt")
    p.sm("derive", "base", "kid", "--copy")
    assert p.read("results/kid/results/first.txt").strip() == "3"
    p.write("workflow/rules/kid.smk", """
use rule up_static as up_static_kid with:
    output: value="results/changed.txt"
    params: n=7
""")
    p.sm("restore")
    p.commit()
    p.snakemake("kid", "results/read.txt", "results/path.txt")
    assert p.read("results/kid/results/read.txt").splitlines() == ["7", "7"]
    assert p.read("results/kid/results/path.txt").strip() == "results/changed.txt"
