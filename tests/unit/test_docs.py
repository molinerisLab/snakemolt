from pathlib import Path

from snakemolt import docs

RULES = '''#: @module: Alignment rules.
#: Reads are aligned per sample.

#:
#: @summary: Align one sample
#: @tags: align, star
#: Uses STAR in two-pass mode.
#:
rule align:
    input:
        #: Trimmed reads.
        reads="results/trim/{sample}.fq.gz",
        #: Genome index.
        index=config["ref"] + "/star",
        "positional.txt",
        lambda_in=lambda wc: f"x/{wc.sample}",
        bams=expand("results/{s}.bam",
                    s=config["samples"]),
    output:
        #: Sorted alignments.
        #: Columns: none.
        bam=temp("results/align/{sample}.bam"),
        unpack(outs),
    log:
        #: STAR's log.
        "logs/{sample}.log",
    params:
        threads=4,
    shell:
        """
        #: not a doc comment, inside a string
        rule not_a_rule:
        STAR ...
        """


rule nosummary:
    output: "x.txt"
    shell: "touch {output}"
'''


def parse(text, rel="workflow/rules/align.smk"):
    name = Path(rel).stem
    fd = docs.FileDoc(rel, f"rules/{name}.md", f"rules/{name}.smk", "workflow")
    p = docs._Parser(text, rel)
    p.parse(fd)
    return fd, p.findings


def test_rules_entries_and_forms():
    fd, findings = parse(RULES)
    assert fd.description == "Alignment rules. Reads are aligned per sample."
    assert [r.name for r in fd.rules] == ["align", "nosummary"]
    r = fd.rules[0]
    assert r.summary == "Align one sample" and r.tag_list == ["align", "star"]
    assert r.text == ["Uses STAR in two-pass mode."]
    e = {(x.directive, x.name): x for x in r.entries}
    assert e[("input", "reads")].pattern == "results/trim/{sample}.fq.gz"
    assert e[("input", "reads")].description == "Trimmed reads."
    assert e[("input", "index")].pattern is None and e[("input", "index")].unsupported is None  # unresolved, no warning
    assert e[("input", None)].unsupported.startswith("a positional entry")
    assert e[("input", "lambda_in")].pattern is None
    assert e[("input", "bams")].unsupported.startswith("expand()") and e[("input", "bams")].pattern == "results/{s}.bam"
    assert e[("output", "bam")].pattern == "results/align/{sample}.bam" and e[("output", "bam")].flags == ["temp"]
    assert e[("output", "bam")].columns == "none."
    assert e[("output", None)].unsupported.startswith("a positional entry")
    log = e[("log", None)]
    assert log.unsupported.startswith("a positional") and log.doc == []
    # documenting a positional entry is an orphaned comment
    assert any("only named entries can be documented" in f.message for f in findings)
    assert not any("inside a string" in f.message for f in findings)


def test_orphans_and_module_blocks():
    text = '''#: @module: A file.
import os

#: floating comment

#: above an include
include: "other.smk"

rule a:
    #: above a directive
    input:
        x="a",
    params:
        #: above a param
        p=1,
    shell: "true"

#: @module: again
#: at the end
'''
    fd, findings = parse(text)
    msgs = [f"{f.where} {f.message}" for f in findings]
    assert fd.description == "A file."
    assert any(":4 " in m and "blank line" in m for m in msgs)
    assert any(":6 " in m and "not above a rule" in m for m in msgs)
    assert any(":10 " in m and "'input:' directive" in m for m in msgs)
    assert any(":14 " in m and "entries of input" in m for m in msgs)
    assert any(":18 " in m and "second @module" in m for m in msgs)


def test_overrides_imports_and_copied_blocks():
    text = '''#: @module: Overrides of kid.

# >>> snakemolt: copied from workflow/rules/par.smk
#: @module: Overrides of par.

#: @summary: par's change
use rule top as top_par with:
    params:
        n=3
# <<< snakemolt

#:
#: @summary: kid's change
#:
use rule top_par as top_kid with:
    # a stub comment
    params:
        n=1
'''
    fd, findings = parse(text, "workflow/rules/kid.smk")
    assert findings == []
    assert fd.description == "Overrides of kid."
    par, kid = fd.rules
    assert par.copied_from == "workflow/rules/par.smk" and par.base == "top"
    assert kid.base == "top_par" and kid.body == "params:\n    n=1" and kid.summary == "kid's change"
    page = docs.render_page(fd, {})
    assert "(par.md" not in page and "[`top_par`](kid.md#rule-top_par)" in page


def project_with(make_project, files):
    base = {
        "snakemolt.toml": '[snakemolt]\nversion = "0.1.0.dev0"\n\n[docs]\nno_summary = ["all", "nosummary"]\n',
        "workflow/Snakefile": '''#: @module: Entry.
module stats:
    snakefile: SM.path("modules/stats/workflow/Snakefile")
    config: config

use rule * from stats as stats_*

rule all:
    input: "x"
''',
        "workflow/modules/stats/workflow/Snakefile": '''#: @module: Stats module.

#: @summary: Top words
#: @tags: stats
rule top_words:
    output:
        #: The top words.
        top="results/top.tsv",
    shell: "true"
''',
        "workflow/rules/align.smk": RULES,
    }
    base.update(files)
    return make_project(base)


def test_generate_index_and_lint(make_project):
    p = project_with(make_project, {"config/kid.yaml": "# kid\n", "workflow/rules/kid.smk":
                                    "#: @module: kid.\n\nuse rule stats_top_words as stats_top_words_kid with:\n    params:\n        n=1\n"})
    rep = docs.generate(p)
    assert set(rep.pages) == {"index.md", "Snakefile.md", "modules/stats/workflow/Snakefile.md",
                              "rules/align.md", "rules/kid.md"}
    idx = rep.pages["index.md"]
    assert "| `stats_top_words` (`top_words` in module stats) | Top words |" in idx
    assert "## Analysis overrides\n\n- [rules/kid.smk](rules/kid.md)" in idx
    assert "### stats" in idx and "### align" in idx
    kid = rep.pages["rules/kid.md"]
    assert "[`stats_top_words`](../modules/stats/workflow/Snakefile.md#rule-top_words)" in kid
    msgs = [str(f) for f in rep.findings]
    assert "warning: workflow/rules/kid.smk:3: override 'stats_top_words_kid' has no @summary" in msgs
    assert not any("nosummary" in m and "error" in m for m in msgs)  # exempt in snakemolt.toml
    assert any(m.startswith("warning: workflow/rules/align.smk:") and "expand()" in m for m in msgs)
    # without the exemption, a rule with no summary is an error
    (p.root / "snakemolt.toml").write_text('[snakemolt]\nversion = "0.1.0.dev0"\n')
    assert any(f.level == "error" and "'nosummary' has no @summary" in f.message for f in docs.generate(p).findings)


def test_build_check_and_cleanup(make_project):
    p = project_with(make_project, {})
    assert len(docs.check(p).stale) == 4
    rep = docs.build(p)
    assert len(rep.written) == 4 and docs.check(p).stale == []
    assert docs.build(p).written == []  # deterministic
    (p.root / "workflow/rules/align.smk").unlink()
    st = docs.check(p).stale
    assert "docs/reference/rules/align.md documents a file that no longer exists" in st
    rep = docs.build(p)
    assert rep.removed == ["rules/align.md"] and not (p.root / "docs/reference/rules").exists()
    (p.root / "docs/reference/index.md").write_text("edited by hand")
    assert docs.check(p).stale == ["docs/reference/index.md is out of date"]


def test_rules_inside_if_blocks_and_raw_expand():
    fd, _ = parse('''#: @module: Conditional rules.

if config["paired"]:

    #: @summary: Paired
    rule paired:
        output:
            #: Pairs.
            out=expand(r"results/{s}.pairs", s=config["samples"]),
        shell: "true"
else:
    rule single:
        output: "results/single.txt"
        shell: "true"
''')
    assert [r.name for r in fd.rules] == ["paired", "single"]
    assert fd.rules[0].summary == "Paired" and fd.rules[0].entries[0].pattern == "results/{s}.pairs"


def test_module_prefix_follows_the_module_name_not_its_directory(make_project):
    p = make_project({
        "workflow/Snakefile": '''module align:
    config: config
    snakefile: SM.path("modules/rna-align/workflow/Snakefile")

use rule * from align as align_*
''',
        "workflow/modules/rna-align/workflow/Snakefile": 'include: "rules/star.smk"\n',
        "workflow/modules/rna-align/workflow/rules/star.smk": "rule star:\n    shell: 'true'\n",
        "workflow/rules/extra/qc.smk": "rule qc:\n    shell: 'true'\n",
    })
    from snakemolt.lifecycle import known_rules

    assert "align_star" in docs.rule_index(docs.collect(p)[0])
    assert {"align_star", "qc"} <= known_rules(p)


def test_coverage_counts_warned_entries(make_project):
    p = project_with(make_project, {})
    c = docs.coverage(p, docs.collect(p)[0])
    assert c.decls_warned == 1  # expand() in align
    assert "1 read with a warning" in docs.generate(p).pages["index.md"]


def test_multiline_if_header_and_indented_module(make_project):
    p = make_project({
        "workflow/Snakefile": '''if (
    config["a"]
    and config["b"]
):
    module align:
        snakefile: SM.path("modules/rna-align/workflow/Snakefile")
        config: config

    use rule * from align as align_*

    #: @summary: Conditional top rule
    rule top_cond:
        output:
            #: Out.
            x="results/top.txt",
        shell: "true"
''',
        "workflow/modules/rna-align/workflow/Snakefile": (
            "#: @summary: Align reads\nrule star:\n    shell: 'true'\n"
        ),
    })
    idx = docs.rule_index(docs.collect(p)[0])
    assert {"align_star", "top_cond"} <= set(idx)


def test_single_line_multi_entry_directive():
    fd, findings = parse('''#: @module: Pair rules.

#: @summary: Combine two inputs
rule pair:
    input: a="results/a,1.txt", b=expand("results/{s}.txt", s=SAMPLES)  # inline comment, ignored
    output:
        left="results/l.txt", right="results/r.txt"
    shell: "true"
''')
    assert not findings
    r = fd.rules[0]
    ins = [(e.name, e.pattern) for e in r.entries if e.directive == "input"]
    outs = [(e.name, e.pattern) for e in r.entries if e.directive == "output"]
    assert ins == [("a", "results/a,1.txt"), ("b", "results/{s}.txt")]
    assert outs == [("left", "results/l.txt"), ("right", "results/r.txt")]


def test_multiline_directive_opening_comments_and_trailing_siblings():
    fd, _ = parse('''#: @module: Multi rules.

#: @summary: Complex directives
rule multi:
    input: first="results/first.txt", a=expand(  # inline comment on open line
        "results/{s}.txt",  # inline comment inside
        s=SAMPLES,
    ), extra="results/extra.txt"
    output:
        bams=expand(  # all bams
            "results/{s} #1.bam",
            s=SAMPLES,
        )
    shell: "true"
''')
    r = fd.rules[0]
    ins = [(e.name, e.pattern, e.unsupported) for e in r.entries if e.directive == "input"]
    outs = [(e.name, e.pattern) for e in r.entries if e.directive == "output"]
    assert ins == [
        ("first", "results/first.txt", None),
        ("a", "results/{s}.txt", "expand() (the pattern is shown before expansion)"),
        ("extra", "results/extra.txt", None),
    ]
    assert outs == [("bams", "results/{s} #1.bam")]


def test_multiline_triple_quoted_input_does_not_swallow_output_directive():
    assert docs._depth('a = """a " (b"""') == 0
    fd, _ = parse('''#: @module: Triple quote.

#: @summary: Triple quoted expand
rule tq:
    input:
        a=expand("""
results/{s}.txt
""", s=SAMPLES)
    output:
        out="results/out.txt"
    shell: "true"
''')
    r = fd.rules[0]
    assert [(e.directive, e.name) for e in r.entries] == [("input", "a"), ("output", "out")]


def test_module_header_running_into_rule_preserves_rule_tags():
    fd, findings = parse('''#: @module: Kid overrides
#: Continued description.
#: @supersedes: stats_top_words_gp
#: @summary: Keep top 2
use rule stats_top_words as stats_top_words_kid with:
    params:
        n=2
''', "workflow/rules/kid.smk")
    assert findings == []
    assert fd.description == "Kid overrides Continued description."
    assert len(fd.rules) == 1
    r = fd.rules[0]
    assert r.summary == "Keep top 2"
    assert r.tags.get("supersedes") == "stats_top_words_gp"


def test_col0_string_inside_multiline_input_preserves_following_output():
    fd, _ = parse('''#: @module: Copy.

#: @summary: Copy a sample
rule copy_sample:
    input:
        #: A sample
        txt=(
"../../data/s1.txt"
        )
    output:
        #: The copy
        copied="results/doccase.txt"
    shell: "cp {input} {output}"
''')
    r = fd.rules[0]
    assert [(e.directive, e.name) for e in r.entries] == [("input", "txt"), ("output", "copied")]
