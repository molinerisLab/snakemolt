import pytest

pytestmark = pytest.mark.integration


def scheduled_rules(command_result):
    return [
        line.split()[1].rstrip(":")
        for line in (command_result.stdout + command_result.stderr).splitlines()
        if line.startswith("rule ")
    ]


def test_override_chain_and_competing_override(example):
    project = example
    project.snakemolt("new", "par")
    project.commit()
    project.snakemolt("derive", "par", "kid")
    project.commit()
    # the child overrides a module rule
    command_output = project.snakemolt("override", "kid", "stats_top_words").stdout
    assert "use rule stats_top_words as stats_top_words_kid" in command_output
    project.append("workflow/rules/kid.smk", "    params:\n        n=1\n")
    project.commit()
    assert (project.root / "results/kid/modifications.smk").is_symlink()
    project.snakemake("kid")
    assert len(project.read("results/kid/results/stats/top_words.tsv").splitlines()) == 2
    assert "stats_top_words_kid" in scheduled_rules(project.snakemake("kid", "-n", "--forceall"))

    # the parent later overrides the same rule: the child must stop, the parent runs
    project.snakemolt("override", "par", "stats_top_words")
    project.append("workflow/rules/par.smk", "    params:\n        n=3\n")
    project.commit()
    assert "stats_top_words_par" in scheduled_rules(project.snakemake("par", "-n", "--forceall"))
    command_result = project.snakemake("kid", "-n", check=False)
    assert command_result.returncode != 0
    message = command_result.stdout + command_result.stderr
    assert "Competing overrides of rule 'stats_top_words'" in message and "stats_top_words_par" in message

    # resolve by rebasing the child's override on the parent's version
    text = project.read("workflow/rules/kid.smk").replace(
        "use rule stats_top_words as stats_top_words_kid",
        "use rule stats_top_words_par as stats_top_words_kid",
    )
    project.write("workflow/rules/kid.smk", text)
    project.commit()
    assert "stats_top_words_kid" in scheduled_rules(project.snakemake("kid", "-n", "--forceall"))
    # override stub on top of the chain extends the newest version
    project.snakemolt("derive", "kid", "grandkid")
    project.commit()
    assert (
        "use rule stats_top_words_kid as stats_top_words_grandkid"
        in project.snakemolt("override", "grandkid", "stats_top_words").stdout
    )


def test_handler_in_rule_file_is_refused(example):
    project = example
    project.snakemolt("new", "a")
    project.write("workflow/rules/a.smk", "onstart:\n    print('hi')\n")
    project.commit()
    command_result = project.snakemake("a", "-n", check=False)
    assert (
        command_result.returncode != 0
        and "'onstart:' is not allowed" in command_result.stdout + command_result.stderr
    )


def test_override_checks_ancestor_files_not_its_own(example):
    project = example
    project.snakemolt("new", "par")
    project.commit()
    project.snakemolt("derive", "par", "kid")
    project.commit()
    # two stubs in a row: the first one is still uncommitted when the second is added
    project.snakemolt("override", "kid", "stats_top_words")
    project.snakemolt("override", "kid", "merge_counts")
    text = project.read("workflow/rules/kid.smk")
    assert "as stats_top_words_kid" in text and "as merge_counts_kid" in text

    # an uncommitted version in the parent's file must not become the stub's base
    project.commit()
    project.snakemolt("override", "par", "count_words")
    command_result = project.snakemolt("override", "kid", "count_words", check=False)
    assert command_result.returncode == 2
    assert "workflow/rules/par.smk" in command_result.stderr and "newest committed version" in command_result.stderr
    assert "count_words_kid" not in project.read("workflow/rules/kid.smk")
    project.commit()
    assert (
        "use rule count_words_par as count_words_kid"
        in project.snakemolt("override", "kid", "count_words").stdout
    )


ALTERNATE_RULES = """#: @module: kid

#: @summary: Count words of the alternate input with a stricter threshold
use rule count_words as count_words_kid with:
    input:
        txt="../../data/alternate/{sample}.txt"
    params:
        min_length=6
"""


def test_override_never_falls_back_to_the_shared_rule(example):
    # ruleorder only prefers the override: without its inputs Snakemake used the shared rule.
    project = example
    project.snakemolt("new", "par")
    project.commit()
    project.snakemolt("derive", "par", "kid")
    project.write("workflow/rules/kid.smk", ALTERNATE_RULES)
    project.snakemolt("restore")
    project.commit()
    for present in ((), ("s1",)):
        for sample_name in present:
            project.write(f"data/alternate/{sample_name}.txt", project.read(f"data/{sample_name}.txt"))
        project.commit()
        command_result = project.snakemake("kid", "-F", check=False)
        assert command_result.returncode != 0, present
        message = command_result.stdout + command_result.stderr
        missing = "s2" if present else "s1"
        assert "count_words" not in scheduled_rules(command_result), present
        assert (
            "Missing input files for rule count_words_kid" in message
            and f"data/alternate/{missing}.txt" in message
        )
    for sample_name in ("s2", "s3"):
        project.write(f"data/alternate/{sample_name}.txt", project.read(f"data/{sample_name}.txt"))
    project.commit()
    log = project.snakemake("kid", "-F").stderr
    assert log.count("(Rule: count_words_kid)") == 3 and "(Rule: count_words)" not in log
    # the shared rule's name, given on the command line, means the analysis's version
    assert scheduled_rules(project.snakemake("kid", "-n", "-R", "count_words")).count("count_words_kid") == 3


def test_rule_reference_resolves_to_the_override(example):
    # input: rules.upstream.output pinned the shared producer, bypassing ruleorder.
    project = example
    project.append(
        "workflow/rules/count.smk",
        """
rule upstream:
    output: "results/up.txt"
    params: n=3
    shell: "echo {params.n} > {output}"

rule downstream:
    input: rules.upstream.output
    output: "results/down.txt"
    shell: "cp {input} {output}"
""",
    )
    project.snakemolt("new", "par")
    project.commit()
    project.snakemolt("derive", "par", "kid")
    project.write(
        "workflow/rules/kid.smk",
        "#: @module: kid\n\n#: @summary: n 7\n"
        "use rule upstream as upstream_kid with:\n    params:\n        n=7\n",
    )
    project.snakemolt("restore")
    project.commit()
    project.snakemake("kid", "results/down.txt")
    project.snakemake("par", "results/down.txt")
    assert project.read("results/kid/results/down.txt").strip() == "7"
    assert project.read("results/par/results/down.txt").strip() == "3"


PRODUCER_RULES = """
rule upstream:
    output: "results/first.txt"
    params: n=3
    shell: "echo {params.n} > {output}"

rule downstream:
    input: rules.upstream.output
    output: "results/second.txt"
    shell: "cat {input} > {output}"
"""


def override_upstream_rule(project, extra=""):
    project.write(
        "workflow/rules/kid.smk",
        "#: @module: kid\n\n#: @summary: n 7\n"
        "use rule upstream as upstream_kid with:\n    params:\n        n=7\n" + extra,
    )
    project.snakemolt("restore")
    project.commit()


@pytest.mark.parametrize("reuse", [False, True])
def test_rule_reference_follows_an_override_that_moves_the_output(example, reuse):
    project = example
    project.append("workflow/rules/count.smk", PRODUCER_RULES)
    project.snakemolt("new", "par")
    project.commit()
    project.snakemake("par", "results/second.txt")
    project.snakemolt("derive", "par", "kid", *(["--copy"] if reuse else []))
    override_upstream_rule(project, '    output:\n        "results/changed.txt"\n')
    project.snakemake("kid", "-F", "results/second.txt")
    assert project.read("results/kid/results/second.txt").strip() == "7"
    assert project.read("results/par/results/second.txt").strip() == "3"


def test_rule_reference_keeps_the_override_against_a_competing_producer(example):
    project = example
    project.append(
        "workflow/rules/count.smk",
        PRODUCER_RULES
        + """
rule alternative:
    output: "results/first.txt"
    shell: "echo 11 > {output}"

ruleorder: alternative > upstream
""",
    )
    project.snakemolt("new", "par")
    project.commit()
    project.snakemolt("derive", "par", "kid")
    override_upstream_rule(project)
    project.snakemake("par", "results/second.txt")
    project.snakemake("kid", "results/second.txt")
    assert project.read("results/par/results/second.txt").strip() == "3"
    assert project.read("results/kid/results/second.txt").strip() == "7"


def test_rule_reference_to_an_override_with_other_outputs_is_refused(example):
    project = example
    project.append("workflow/rules/count.smk", PRODUCER_RULES)
    project.snakemolt("new", "par")
    project.commit()
    project.snakemolt("derive", "par", "kid")
    override_upstream_rule(project, '    output:\n        "results/x.txt",\n        "results/y.txt"\n')
    command_result = project.snakemake("kid", "-n", "results/second.txt", check=False)
    assert command_result.returncode != 0
    command_output = command_result.stdout + command_result.stderr  # Snakemake prints workflow errors to stdout
    assert (
        "Rule 'downstream' takes results/first.txt from rules.upstream.output" in command_output
        and "upstream_kid" in command_output
    )
    assert not (project.root / "results/kid/results/x.txt").exists()


def test_rule_reference_follows_a_moved_output_by_name(example):
    project = example
    project.append(
        "workflow/rules/count.smk",
        """
rule upstream:
    output: small="results/small.txt", big="results/big.txt"
    params: n=3
    shell: "echo {params.n} > {output.small}; echo 100 > {output.big}"

rule downstream:
    input: rules.upstream.output.small
    output: "results/second.txt"
    shell: "cat {input} > {output}"
""",
    )
    project.snakemolt("new", "par")
    project.commit()
    project.snakemolt("derive", "par", "kid")
    override_upstream_rule(
        project, '    output:\n        big="results/kid_big.txt",\n        small="results/kid_small.txt"\n'
    )
    project.snakemake("kid", "results/second.txt")
    assert project.read("results/kid/results/second.txt").strip() == "7"


@pytest.mark.parametrize("kind,out_block", [
    ("swap", '        a="results/b.txt",\n        b="results/a.txt",\n'),
    ("shift", '        a="results/b.txt",\n        b="results/c.txt",\n'),
])
def test_rule_reference_swap_and_shift_rebind(example, kind, out_block):
    project = example
    project.append(
        "workflow/rules/count.smk",
        """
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
""",
    )
    project.snakemolt("new", "par")
    project.commit()
    project.snakemolt("derive", "par", "kid")
    project.write(
        "workflow/rules/kid.smk",
        "#: @module: kid\n\n#: @summary: move pair\n"
        "use rule make_pair as make_pair_kid with:\n    output:\n" + out_block,
    )
    project.snakemolt("restore")
    project.commit()
    project.snakemake("kid", "results/joined.txt")
    assert project.read("results/kid/results/joined.txt").strip() == "A\tB"


def test_rule_reference_named_expand_rebind(example):
    project = example
    project.append(
        "workflow/rules/count.smk",
        """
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
""",
    )
    project.snakemolt("new", "par")
    project.commit()
    project.snakemolt("derive", "par", "kid")
    project.write(
        "workflow/rules/kid.smk",
        "#: @module: kid\n\n#: @summary: move expand\n"
        "use rule make_many as make_many_kid with:\n"
        "    output:\n"
        '        xs=expand("results/m2/{s}.txt", s=["s1", "s2"]),\n'
        '        extra="results/m2/extra.txt",\n'
        '        bonus="results/m2/bonus.txt",\n',
    )
    project.snakemolt("restore")
    project.commit()
    project.snakemake("kid", "results/used.txt")
    assert project.read("results/kid/results/used.txt").splitlines() == ["ok", "ok"]
    assert (project.root / "results/kid/results/m2/s1.txt").is_file()


def test_conditional_override_off_keeps_shared_rule_and_reference(example):
    project = example
    project.append("workflow/rules/count.smk", PRODUCER_RULES)
    project.snakemolt("new", "par")
    project.commit()
    project.snakemolt("derive", "par", "kid")
    project.write(
        "workflow/rules/kid.smk",
        "#: @module: kid\n\n"
        "if config['count']['min_length'] > 2:\n"
        "    #: @summary: conditional override\n"
        "    use rule upstream as upstream_kid with:\n"
        "        params:\n"
        "            n=7\n",
    )
    project.snakemolt("restore")
    project.commit()
    # min_length is 1 (condition False): shared rule stays active and rules.upstream.output works
    project.snakemake("kid", "results/second.txt")
    assert project.read("results/kid/results/second.txt").strip() == "3"
    # Turning condition True activates upstream_kid
    project.append("config/kid.yaml", "count: {min_length: 4}\n")
    project.commit()
    project.snakemake("kid", "results/second.txt")
    assert project.read("results/kid/results/second.txt").strip() == "7"


def test_override_rebinds_input_function_and_moved_checkpoint(example):
    project = example
    project.append(
        "workflow/rules/count.smk",
        """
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
""",
    )
    project.snakemolt("new", "par")
    project.commit()
    project.snakemolt("derive", "par", "kid")
    project.write(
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
    project.snakemolt("restore")
    project.commit()
    project.snakemake("kid", "results/fn_out.txt", "results/cp_out.txt")
    assert project.read("results/kid/results/fn_out.txt").strip() == "override"
    assert project.read("results/kid/results/cp_out.txt").strip() == "cp_override"


@pytest.mark.parametrize("xs", [["one", "two", "three"], ["one"]])
def test_named_multifile_collection_rebinds_growth_and_shrinkage(example, xs):
    project = example
    project.append(
        "workflow/rules/count.smk",
        """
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
""",
    )
    project.snakemolt("new", "par")
    project.commit()
    project.snakemolt("derive", "par", "kid")
    project.write(
        "workflow/rules/kid.smk",
        "#: @module: kid\n\n#: @summary: resize pieces\n"
        "use rule up as up_kid with:\n"
        f'    output: pieces=expand("results/{{x}}.txt", x={xs!r})\n',
    )
    project.snakemolt("restore")
    project.commit()
    project.snakemake("kid", "results/named.txt", "results/pos.txt", "results/fn.txt")
    expected = [f"results/{sample_name}.txt" for sample_name in xs]
    assert project.read("results/kid/results/named.txt").splitlines() == expected
    assert project.read("results/kid/results/pos.txt").splitlines() == expected
    assert project.read("results/kid/results/fn.txt").splitlines() == expected


@pytest.mark.parametrize("consumer_input", [
    "ps=rules.up.output.pieces[:2]",
    "first=rules.up.output.pieces[0]",
    "rules.up.output.pieces[0], rules.up.output.pieces[1]",
])
def test_ambiguous_resized_multifile_reference_is_refused(example, consumer_input):
    project = example
    project.append(
        "workflow/rules/count.smk",
        f"""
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
""",
    )
    project.snakemolt("new", "par")
    project.commit()
    project.snakemolt("derive", "par", "kid")
    project.write(
        "workflow/rules/kid.smk",
        "#: @module: kid\n\n#: @summary: grow pieces\n"
        "use rule up as up_kid with:\n"
        '    output: pieces=expand("results/{x}.txt", x=["one", "two", "three"])\n',
    )
    project.snakemolt("restore")
    project.commit()
    # Static bounded slice / indexed selection is refused instead of silently expanding to 3 files
    command_result = project.snakemake("kid", "-n", "results/combined.txt", check=False)
    assert command_result.returncode != 0
    command_output = command_result.stdout + command_result.stderr
    assert (
        "changed its length from 2 to 3" in command_output
        and "lambda wc: rules.up.output.pieces" in command_output
    )


def test_bounded_slice_input_function_and_empty_collection_and_whole_output(example):
    project = example
    project.append(
        "workflow/rules/count.smk",
        """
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
""",
    )
    project.snakemolt("new", "par")
    project.commit()
    project.snakemolt("derive", "par", "kid")
    # 1) Originally empty named collection expands cleanly to 3 files
    project.write(
        "workflow/rules/kid.smk",
        "#: @module: kid\n\n#: @summary: expand empty pieces\n"
        "use rule up_empty as up_empty_kid with:\n"
        "    output:\n"
        '        anchor="results/e/anchor.txt",\n'
        '        pieces=expand("results/e/{x}.txt", x=["one", "two", "three"]),\n',
    )
    project.snakemolt("restore")
    project.commit()
    project.snakemake("kid", "results/e_out.txt", "results/e_limited.txt")
    assert project.read("results/kid/results/e_out.txt").splitlines() == [
        "results/e/one.txt",
        "results/e/two.txt",
        "results/e/three.txt",
    ]
    assert project.read("results/kid/results/e_limited.txt").splitlines() == [
        "results/e/one.txt",
        "results/e/two.txt",
    ]
    # 2) Whole-output reference when override adds a third named output 'c' is refused loudly
    project.append(
        "workflow/rules/kid.smk",
        "\n#: @summary: add third output\n"
        "use rule up_multi as up_multi_kid with:\n"
        "    output:\n"
        '        a="results/m/a.txt",\n'
        '        b="results/m/b.txt",\n'
        '        c="results/m/c.txt",\n',
    )
    project.commit()
    command_result = project.snakemake("kid", "-n", "results/m_whole.txt", check=False)
    assert command_result.returncode != 0
    command_output = command_result.stdout + command_result.stderr
    assert (
        "changes up_multi's outputs from 2 to 3" in command_output
        and "lambda wc: rules.up_multi.output" in command_output
    )


def test_module_prefix_override_not_double_prefixed(example):
    project = example
    project.write(
        "workflow/modules/prefmod/workflow/Snakefile",
        "rule up:\n"
        "    output:\n"
        '        a="a.txt",\n'
        '        pieces=expand("{x}.txt", x=["one", "two"]),\n'
        '    shell: "for f in {output}; do echo $f > $f; done"\n'
        "\n"
        "rule down:\n"
        "    input:\n"
        "        a=rules.up.output.a,\n"
        "        ps=rules.up.output.pieces,\n"
        '        extra="extra.txt",\n'
        '    output: "down.txt"\n'
        '    shell: "cat {input} > {output}"\n',
    )
    snakefile_text = project.read("workflow/Snakefile")
    snakefile_text = snakefile_text.replace(
        "use rule * from stats as stats_*\n",
        "use rule * from stats as stats_*\n\n"
        "module prefmod:\n"
        '    snakefile: SM.path("modules/prefmod/workflow/Snakefile")\n'
        "    config: config\n"
        '    prefix: "sub"\n\n'
        "use rule * from prefmod as prefmod_*\n",
    )
    project.write("workflow/Snakefile", snakefile_text)
    project.snakemolt("new", "par")
    project.commit()
    project.snakemolt("derive", "par", "kid")
    project.write(
        "workflow/rules/kid.smk",
        "#: @module: kid\n\n#: @summary: override module outputs\n"
        "use rule prefmod_up as prefmod_up_kid with:\n"
        "    output:\n"
        '        a="sub/a_new.txt",\n'
        '        pieces=expand("sub/{x}.txt", x=["one", "two", "three"]),\n',
    )
    project.snakemolt("restore")
    project.commit()
    extra = project.root / "results/kid/sub/extra.txt"
    extra.parent.mkdir(parents=True, exist_ok=True)
    extra.write_text("sub/extra.txt\n")
    project.snakemake("kid", "sub/down.txt")
    assert project.read("results/kid/sub/down.txt").splitlines() == [
        "sub/a_new.txt",
        "sub/one.txt",
        "sub/two.txt",
        "sub/three.txt",
        "sub/extra.txt",
    ]


def test_ancient_wrapped_collection_and_name_directive_and_default_target(example):
    import os

    from snakemolt.layer import _RuleRegistry

    # _RuleRegistry.get must honor aliases (OrderedDict.get skips __missing__)
    rule_registry = _RuleRegistry({"up_kid": "new_rule"}, {"up": "up_kid"})
    assert rule_registry.get("up") == "new_rule" and rule_registry.get("missing", "d") == "d"

    project = example
    project.append(
        "workflow/rules/count.smk",
        """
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
""",
    )
    project.snakemolt("new", "par")
    project.commit()
    project.snakemolt("derive", "par", "kid")
    project.write(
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
    project.snakemolt("restore")
    project.commit()
    project.snakemake("kid", "results/anc_out.txt", "results/ae_out.txt", "results/na_out.txt")
    assert project.read("results/kid/results/anc_out.txt").splitlines() == [
        "results/anc/one.txt",
        "results/anc/two.txt",
        "results/anc/three.txt",
    ]
    assert project.read("results/kid/results/ae_out.txt").splitlines() == [
        "results/ae/x.txt",
        "results/ae/y.txt",
    ]
    assert project.read("results/kid/results/na_out.txt").splitlines() == [
        "results/na/a.txt",
        "results/na/b.txt",
        "results/na/c.txt",
    ]
    # Verify ancient() flag was preserved: bumping input mtime does not trigger down_anc rerun
    first_output_path = project.root / "results/kid/results/anc/one.txt"
    original_stat = first_output_path.stat()
    os.utime(first_output_path, (original_stat.st_atime + 60, original_stat.st_mtime + 60))
    assert "down_anc" not in scheduled_rules(project.snakemake("kid", "-n", "results/anc_out.txt"))

    # A bounded slice of ancient(...) must still be refused on resize
    project.append(
        "workflow/rules/count.smk",
        """
rule down_anc_slice:
    input: ancient(rules.up_anc.output.pieces)[:2]
    output: "results/anc_slice.txt"
    shell: "cat {input} > {output}"
""",
    )
    slice_result = project.snakemake("kid", "-n", "results/anc_slice.txt", check=False)
    assert (
        slice_result.returncode != 0
        and "changed its length from 2 to 3" in slice_result.stdout + slice_result.stderr
    )


def test_overridden_default_target_updates_and_cleans_temp(example):
    project = example
    snakefile_text = project.read("workflow/Snakefile").replace(
        'rule all:\n    input:\n        SM.targets(["results/stats/top_words.tsv"]),\n',
        "rule all:\n"
        "    output:\n"
        '        keep="results/kept.txt",\n'
        '        tmp=temp("results/tmp.txt"),\n'
        '    params: tag="base"\n'
        '    shell: "echo {params.tag} > {output.keep} && echo t > {output.tmp}"\n',
    )
    project.write("workflow/Snakefile", snakefile_text)
    project.snakemolt("new", "par")
    project.commit()
    project.snakemolt("derive", "par", "kid")
    project.write(
        "workflow/rules/kid.smk",
        "#: @module: kid\n\n#: @summary: override default target\n"
        "use rule all as all_kid with:\n"
        '    params: tag="kid"\n',
    )
    project.snakemolt("restore")
    project.commit()
    project.snakemake("kid")
    assert project.read("results/kid/results/kept.txt").strip() == "kid"
    assert not (project.root / "results/kid/results/tmp.txt").exists()


def test_rebind_preserves_generator_input_alongside_overridden_rule(example):
    project = example
    project.append(
        "workflow/rules/count.smk",
        """
rule prod_gen:
    output: "results/pg/old.txt"
    params: tag="prod_old"
    shell: "echo {params.tag} > {output}"

rule cons_gen:
    input: (f"results/pg/{x}.txt" for x in ["g1", "g2"]), rules.prod_gen.output
    output: "results/pg/out.txt"
    shell: "cat {input} > {output}"
""",
    )
    project.snakemolt("new", "par")
    project.commit()
    project.snakemolt("derive", "par", "kid")
    project.write(
        "workflow/rules/kid.smk",
        "#: @module: kid\n\n#: @summary: move prod_gen\n"
        "use rule prod_gen as prod_gen_kid with:\n"
        '    output: "results/pg/new.txt"\n'
        '    params: tag="prod_new"\n',
    )
    project.snakemolt("restore")
    project.commit()
    group_output_dir = project.root / "results/kid/results/pg"
    group_output_dir.mkdir(parents=True, exist_ok=True)
    (group_output_dir / "g1.txt").write_text("g1\n")
    (group_output_dir / "g2.txt").write_text("g2\n")
    project.snakemake("kid", "results/pg/out.txt")
    assert project.read("results/kid/results/pg/out.txt").splitlines() == ["g1", "g2", "prod_new"]


def test_extended_checkpoint_override_keeps_intermediate_proxy_name(example):
    project = example
    project.append(
        "workflow/rules/count.smk",
        """
checkpoint choose:
    output: "results/choose.txt"
    params: v="shared"
    shell: "echo {params.v} > {output}"
""",
    )
    project.snakemolt("new", "base")
    project.write(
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
    project.commit()
    project.snakemolt("derive", "base", "kid")
    project.write(
        "workflow/rules/kid.smk",
        "#: @module: kid\n\n"
        "#: @summary: extend choose_base\n"
        "use rule choose_base as choose_kid with:\n"
        '    params: v="kid"\n',
    )
    project.snakemolt("restore")
    project.commit()
    project.snakemake("kid", "results/use_cp.txt")
    assert project.read("results/kid/results/use_cp.txt").strip() == "kid"


def test_mutated_ancient_list_and_nested_generator_and_non_output_refs(example):
    project = example
    project.append(
        "workflow/rules/count.smk",
        """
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
""",
    )
    project.snakemolt("new", "base")
    project.commit()
    project.snakemolt("derive", "base", "kid")
    project.write(
        "workflow/rules/kid.smk",
        "#: @module: kid\n\n#: @summary: params only\n"
        "use rule up_mut as up_mut_kid with:\n"
        '    params: tag="irrelevant"\n',
    )
    project.snakemolt("restore")
    project.commit()
    mutation_output_dir = project.root / "results/kid/results/mut"
    mutation_output_dir.mkdir(parents=True, exist_ok=True)
    (mutation_output_dir / "seed.txt").write_text("seed\n")
    (mutation_output_dir / "extra.txt").write_text("EXTRA\n")
    (mutation_output_dir / "g1.txt").write_text("hello\n")
    (mutation_output_dir / "g2.txt").write_text("hi\n")
    project.snakemake(
        "kid",
        "results/mut/app.txt",
        "results/mut/rev.txt",
        "results/mut/pop.txt",
        "results/mut/ngen.txt",
        "results/mut/non_out.txt",
    )
    assert project.read("results/kid/results/mut/app.txt").splitlines() == [
        "results/mut/one.txt",
        "results/mut/two.txt",
        "EXTRA",
        "hello",
    ]
    assert project.read("results/kid/results/mut/rev.txt").splitlines() == [
        "results/mut/two.txt",
        "results/mut/one.txt",
    ]
    assert project.read("results/kid/results/mut/pop.txt").splitlines() == ["results/mut/one.txt"]
    assert project.read("results/kid/results/mut/ngen.txt").splitlines() == [
        "hello",
        "hi",
        "results/mut/one.txt",
        "results/mut/two.txt",
    ]
    assert project.read("results/kid/results/mut/non_out.txt").splitlines() == ["seed"]


def test_static_params_follow_moved_output_in_copied_child(example):
    project = example
    project.append(
        "workflow/rules/count.smk",
        """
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
""",
    )
    project.snakemolt("new", "base")
    project.commit()
    project.snakemake("base", "results/read.txt")
    project.snakemolt("derive", "base", "kid", "--copy")
    assert project.read("results/kid/results/first.txt").strip() == "3"
    project.write(
        "workflow/rules/kid.smk",
        """
use rule up_static as up_static_kid with:
    output: value="results/changed.txt"
    params: n=7
""",
    )
    project.snakemolt("restore")
    project.commit()
    project.snakemake("kid", "results/read.txt", "results/path.txt")
    assert project.read("results/kid/results/read.txt").splitlines() == ["7", "7"]
    assert project.read("results/kid/results/path.txt").strip() == "results/changed.txt"


def planned_job(command_result, rule):
    """The dry-run entry of one job of a rule, as printed by Snakemake."""
    output = command_result.stdout + command_result.stderr
    return output.split(f"rule {rule}:\n", 1)[1].split("Shell command:", 1)[0]


def override_count_words_twice(project):
    """par overrides count_words, kid extends par's version."""
    project.snakemolt("new", "par")
    project.commit()
    project.snakemolt("derive", "par", "kid")
    project.commit()
    for name in ("par", "kid"):
        project.snakemolt("override", name, "count_words")
        project.append(f"workflow/rules/{name}.smk", "    params:\n        min_length=2\n")
        project.commit()


def test_threads_and_resources_of_a_rule_apply_to_its_overrides(example):
    project = example
    override_count_words_twice(project)
    project.snakemolt("override", "kid", "stats_top_words")
    project.append("workflow/rules/kid.smk", "    params:\n        n=1\n    threads: 2\n")
    project.commit()
    # the profile every analysis uses, as on a cluster
    project.append(
        "workflow/profiles/default/config.yaml",
        "set-threads:\n  count_words: 4\n  stats_top_words: 3\n"
        "set-resources:\n  count_words:\n    mem_mb: 1234\n    runtime: 10\n",
    )
    project.commit()
    for name in ("par", "kid"):
        job = planned_job(project.snakemake(name, "-n", "-c8"), f"count_words_{name}")
        assert "threads: 4\n" in job and "mem_mb=1234" in job and "runtime=10" in job
    # as in Snakemake, the setting also wins over the threads written in the rule
    assert "threads: 3\n" in planned_job(project.snakemake("kid", "-n", "-c8"), "stats_top_words_kid")


def test_settings_of_the_override_win_over_those_of_the_rule(example):
    project = example
    override_count_words_twice(project)
    options = ("-n", "-c8", "--set-threads", "count_words=4", "count_words_par=2")
    assert "threads: 2\n" in planned_job(project.snakemake("kid", *options), "count_words_kid")
    job = planned_job(
        project.snakemake("kid", *options, "count_words_kid=3", "--set-resources", "count_words:mem_mb=1234",
                          "count_words:runtime=10", "count_words_kid:mem_mb=99"),
        "count_words_kid",
    )
    assert "threads: 3\n" in job and "mem_mb=99" in job and "runtime=10" in job


def test_group_of_a_rule_applies_to_its_overrides(example):
    project = example
    override_count_words_twice(project)

    def groups(*assignments):
        command_result = project.snakemake("kid", "-n", "--groups", *assignments)
        return (command_result.stdout + command_result.stderr).count("Group job counting ")

    assert groups("count_words_kid=counting") == 3  # one per sample
    assert groups("count_words=counting") == 3
    assert groups("count_words=counting", "count_words_kid=other") == 0


def scheduled_counts(command_result):
    """How many jobs of each rule a dry run plans."""
    output = command_result.stdout + command_result.stderr
    if "Job stats:" not in output:
        return {}
    table = output.split("Job stats:\n", 1)[1].split("\n\n", 1)[0].splitlines()[2:]
    return {rule: int(count) for rule, count in (line.split() for line in table)}


def test_batch_of_a_rule_applies_to_its_override(example):
    project = example
    project.snakemolt("new", "par")
    project.commit()
    project.snakemolt("derive", "par", "kid")
    project.commit()
    project.snakemolt("override", "kid", "merge_counts")
    project.append("workflow/rules/kid.smk", "    threads: 1\n")
    project.commit()
    # a third of the inputs, and nothing beyond the batched rule
    for name, rule in (("par", "merge_counts"), ("kid", "merge_counts"), ("kid", "merge_counts_kid")):
        assert scheduled_counts(project.snakemake(name, "-n", "--batch", f"{rule}=1/3")) == {
            "count_words": 1, "total": 1,
        }
    # batch by batch, the last one completes the analysis
    for batch in (1, 2, 3):
        project.snakemake("kid", "--batch", f"merge_counts={batch}/3")
        assert (project.root / "results/kid/results/stats/top_words.tsv").exists() == (batch == 3)


def test_ancient_input_of_a_rule_applies_to_its_overrides(example):
    project = example
    override_count_words_twice(project)
    project.snakemake("kid")
    project.append("data/s1.txt", "more words\n")
    assert scheduled_counts(project.snakemake("kid", "-n"))["count_words_kid"] == 1
    assert scheduled_counts(project.snakemake("kid", "-n", "--consider-ancient", "count_words=txt")) == {}
