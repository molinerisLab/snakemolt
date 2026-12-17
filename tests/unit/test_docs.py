from pathlib import Path

from snakemolt import docs

ALIGNMENT_RULES = '''#: @module: Alignment rules.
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


def parse_workflow_docs(text, relative_path="workflow/rules/align.smk"):
    name = Path(relative_path).stem
    file_doc = docs.FileDoc(relative_path, f"rules/{name}.md", f"rules/{name}.smk", "workflow")
    parser = docs._WorkflowDocParser(text, relative_path)
    parser.parse(file_doc)
    return file_doc, parser.findings


def test_rules_entries_and_forms():
    file_doc, findings = parse_workflow_docs(ALIGNMENT_RULES)
    assert file_doc.description == "Alignment rules. Reads are aligned per sample."
    assert [rule.name for rule in file_doc.rules] == ["align", "nosummary"]
    rule = file_doc.rules[0]
    assert rule.summary == "Align one sample" and rule.tag_list == ["align", "star"]
    assert rule.text == ["Uses STAR in two-pass mode."]
    entries_by_key = {(entry.directive, entry.name): entry for entry in rule.entries}
    assert entries_by_key[("input", "reads")].pattern == "results/trim/{sample}.fq.gz"
    assert entries_by_key[("input", "reads")].description == "Trimmed reads."
    assert (
        entries_by_key[("input", "index")].pattern is None
        and entries_by_key[("input", "index")].unsupported is None
    )  # unresolved, no warning
    assert entries_by_key[("input", None)].unsupported.startswith("a positional entry")
    assert entries_by_key[("input", "lambda_in")].pattern is None
    assert (
        entries_by_key[("input", "bams")].unsupported.startswith("expand()")
        and entries_by_key[("input", "bams")].pattern == "results/{s}.bam"
    )
    assert entries_by_key[("output", "bam")].pattern == "results/align/{sample}.bam" and entries_by_key[
        ("output", "bam")
    ].flags == ["temp"]
    assert entries_by_key[("output", "bam")].columns == "none."
    assert entries_by_key[("output", None)].unsupported.startswith("a positional entry")
    log_entry = entries_by_key[("log", None)]
    assert log_entry.unsupported.startswith("a positional") and log_entry.doc == []
    # documenting a positional entry is an orphaned comment
    assert any("only named entries can be documented" in finding.message for finding in findings)
    assert not any("inside a string" in finding.message for finding in findings)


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
    file_doc, findings = parse_workflow_docs(text)
    messages = [f"{finding.where} {finding.message}" for finding in findings]
    assert file_doc.description == "A file."
    assert any(":4 " in message and "blank line" in message for message in messages)
    assert any(":6 " in message and "not above a rule" in message for message in messages)
    assert any(":10 " in message and "'input:' directive" in message for message in messages)
    assert any(":14 " in message and "entries of input" in message for message in messages)
    assert any(":18 " in message and "second @module" in message for message in messages)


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
    file_doc, findings = parse_workflow_docs(text, "workflow/rules/kid.smk")
    assert findings == []
    assert file_doc.description == "Overrides of kid."
    parent_rule, child_rule = file_doc.rules
    assert parent_rule.copied_from == "workflow/rules/par.smk" and parent_rule.base == "top"
    assert (
        child_rule.base == "top_par"
        and child_rule.body == "params:\n    n=1"
        and child_rule.summary == "kid's change"
    )
    page = docs.render_page(file_doc, {})
    assert "(par.md" not in page and "[`top_par`](kid.md#rule-top_par)" in page


def create_docs_project(make_project, files):
    base = {
        "snakemolt.toml": '[snakemolt]\nversion = "0.1.0.dev0"\n\n[docs]\nno_summary = ["all", "nosummary"]\n',
        "workflow/Snakefile": """#: @module: Entry.
module stats:
    snakefile: SM.path("modules/stats/workflow/Snakefile")
    config: config

use rule * from stats as stats_*

rule all:
    input: "x"
""",
        "workflow/modules/stats/workflow/Snakefile": """#: @module: Stats module.

#: @summary: Top words
#: @tags: stats
rule top_words:
    output:
        #: The top words.
        top="results/top.tsv",
    shell: "true"
""",
        "workflow/rules/align.smk": ALIGNMENT_RULES,
    }
    base.update(files)
    return make_project(base)


def test_generate_index_and_lint(make_project):
    project = create_docs_project(
        make_project,
        {
            "config/kid.yaml": "# kid\n",
            "workflow/rules/kid.smk": "#: @module: kid.\n\nuse rule stats_top_words as stats_top_words_kid with:\n    params:\n        n=1\n",
        },
    )
    report = docs.generate(project)
    assert set(report.pages) == {
        "index.md",
        "Snakefile.md",
        "modules/stats/workflow/Snakefile.md",
        "rules/align.md",
        "rules/kid.md",
    }
    index_page = report.pages["index.md"]
    assert "| `stats_top_words` (`top_words` in module stats) | Top words |" in index_page
    assert "## Analysis overrides\n\n- [rules/kid.smk](rules/kid.md)" in index_page
    assert "### stats" in index_page and "### align" in index_page
    child_page = report.pages["rules/kid.md"]
    assert "[`stats_top_words`](../modules/stats/workflow/Snakefile.md#rule-top_words)" in child_page
    messages = [str(finding) for finding in report.findings]
    assert "warning: workflow/rules/kid.smk:3: override 'stats_top_words_kid' has no @summary" in messages
    assert not any(
        "nosummary" in message and "error" in message for message in messages
    )  # exempt in snakemolt.toml
    assert any(
        message.startswith("warning: workflow/rules/align.smk:") and "expand()" in message
        for message in messages
    )
    # without the exemption, a rule with no summary is an error
    (project.root / "snakemolt.toml").write_text('[snakemolt]\nversion = "0.1.0.dev0"\n')
    assert any(
        finding.level == "error" and "'nosummary' has no @summary" in finding.message
        for finding in docs.generate(project).findings
    )


def test_build_check_and_cleanup(make_project):
    project = create_docs_project(make_project, {})
    assert len(docs.check(project).stale) == 4
    report = docs.build(project)
    assert len(report.written) == 4 and docs.check(project).stale == []
    assert docs.build(project).written == []  # deterministic
    (project.root / "workflow/rules/align.smk").unlink()
    stale_pages = docs.check(project).stale
    assert "docs/reference/rules/align.md documents a file that no longer exists" in stale_pages
    report = docs.build(project)
    assert report.removed == ["rules/align.md"] and not (project.root / "docs/reference/rules").exists()
    (project.root / "docs/reference/index.md").write_text("edited by hand")
    assert docs.check(project).stale == ["docs/reference/index.md is out of date"]


def test_rules_inside_if_blocks_and_raw_expand():
    file_doc, _ = parse_workflow_docs("""#: @module: Conditional rules.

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
""")
    assert [rule.name for rule in file_doc.rules] == ["paired", "single"]
    assert file_doc.rules[0].summary == "Paired" and file_doc.rules[0].entries[0].pattern == "results/{s}.pairs"


def test_module_prefix_follows_the_module_name_not_its_directory(make_project):
    project = make_project(
        {
            "workflow/Snakefile": """module align:
    config: config
    snakefile: SM.path("modules/rna-align/workflow/Snakefile")

use rule * from align as align_*
""",
            "workflow/modules/rna-align/workflow/Snakefile": 'include: "rules/star.smk"\n',
            "workflow/modules/rna-align/workflow/rules/star.smk": "rule star:\n    shell: 'true'\n",
            "workflow/rules/extra/qc.smk": "rule qc:\n    shell: 'true'\n",
        }
    )
    from snakemolt.lifecycle import known_rules

    assert "align_star" in docs.rule_index(docs.collect(project)[0])
    assert {"align_star", "qc"} <= known_rules(project)


def test_coverage_counts_warned_entries(make_project):
    project = create_docs_project(make_project, {})
    coverage = docs.coverage(project, docs.collect(project)[0])
    assert coverage.decls_warned == 1  # expand() in align
    assert "1 read with a warning" in docs.generate(project).pages["index.md"]


def test_multiline_if_header_and_indented_module(make_project):
    project = make_project(
        {
            "workflow/Snakefile": """if (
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
""",
            "workflow/modules/rna-align/workflow/Snakefile": (
                "#: @summary: Align reads\nrule star:\n    shell: 'true'\n"
            ),
        }
    )
    rule_index = docs.rule_index(docs.collect(project)[0])
    assert {"align_star", "top_cond"} <= set(rule_index)


def test_single_line_multi_entry_directive():
    file_doc, findings = parse_workflow_docs("""#: @module: Pair rules.

#: @summary: Combine two inputs
rule pair:
    input: a="results/a,1.txt", b=expand("results/{s}.txt", s=SAMPLES)  # inline comment, ignored
    output:
        left="results/l.txt", right="results/r.txt"
    shell: "true"
""")
    assert not findings
    rule = file_doc.rules[0]
    input_entries = [(entry.name, entry.pattern) for entry in rule.entries if entry.directive == "input"]
    output_entries = [(entry.name, entry.pattern) for entry in rule.entries if entry.directive == "output"]
    assert input_entries == [("a", "results/a,1.txt"), ("b", "results/{s}.txt")]
    assert output_entries == [("left", "results/l.txt"), ("right", "results/r.txt")]


def test_multiline_directive_opening_comments_and_trailing_siblings():
    file_doc, _ = parse_workflow_docs("""#: @module: Multi rules.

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
""")
    rule = file_doc.rules[0]
    input_entries = [
        (entry.name, entry.pattern, entry.unsupported) for entry in rule.entries if entry.directive == "input"
    ]
    output_entries = [(entry.name, entry.pattern) for entry in rule.entries if entry.directive == "output"]
    assert input_entries == [
        ("first", "results/first.txt", None),
        ("a", "results/{s}.txt", "expand() (the pattern is shown before expansion)"),
        ("extra", "results/extra.txt", None),
    ]
    assert output_entries == [("bams", "results/{s} #1.bam")]


def test_multiline_triple_quoted_input_does_not_swallow_output_directive():
    assert docs._depth('a = """a " (b"""') == 0
    file_doc, _ = parse_workflow_docs('''#: @module: Triple quote.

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
    rule = file_doc.rules[0]
    assert [(entry.directive, entry.name) for entry in rule.entries] == [("input", "a"), ("output", "out")]


def test_module_header_running_into_rule_preserves_rule_tags():
    file_doc, findings = parse_workflow_docs(
        """#: @module: Kid overrides
#: Continued description.
#: @supersedes: stats_top_words_gp
#: @summary: Keep top 2
use rule stats_top_words as stats_top_words_kid with:
    params:
        n=2
""",
        "workflow/rules/kid.smk",
    )
    assert findings == []
    assert file_doc.description == "Kid overrides Continued description."
    assert len(file_doc.rules) == 1
    rule = file_doc.rules[0]
    assert rule.summary == "Keep top 2"
    assert rule.tags.get("supersedes") == "stats_top_words_gp"


def test_col0_string_inside_multiline_input_preserves_following_output():
    file_doc, _ = parse_workflow_docs("""#: @module: Copy.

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
""")
    rule = file_doc.rules[0]
    assert [(entry.directive, entry.name) for entry in rule.entries] == [("input", "txt"), ("output", "copied")]
