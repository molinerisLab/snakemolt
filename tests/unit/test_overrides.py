from pathlib import Path

from snakemolt.overrides import analyze
from snakemolt.scan import scan_text


def files(tmp_path, spec):
    out = []
    for name, text in spec:
        f = tmp_path / f"{name}.smk"
        f.write_text(text)
        out.append((name, f))
    return out


def test_scan_finds_use_rules_rules_handlers_and_doc_tags():
    text = '''
#:
#: @summary: x
#: @supersedes: R_P
#:
use rule R_P as R_C with:
    params: t=1

rule extra_C:
    output: "a"
    shell: """
rule not_a_rule:
"""
use rule * from m as m_*
onstart:
    pass
'''
    r = scan_text(text)
    assert [(u.base, u.new, u.with_, u.module) for u in r.use_rules] == [("R_P", "R_C", True, None), ("*", "m_*", False, "m")]
    assert r.use_rules[0].doc == {"summary": "x", "supersedes": "R_P"}
    assert [x.name for x in r.rules] == ["extra_C"]  # the one inside the triple-quoted string is skipped
    assert r.handlers == [("onstart", 15)]


def test_chain_versions_and_ruleorder(tmp_path):
    fs = files(tmp_path, [
        ("P", "use rule R as R_P with:\n    params: t=1\n"),
        ("C", "use rule R_P as R_C with:\n    params: t=2\n"),
    ])
    p = analyze(fs)
    assert not p.problems
    assert p.ruleorder_groups() == [["R_C", "R_P", "R"]]
    assert p.newest("R") == "R_C"


def test_competing_override_is_reported_and_supersedes_resolves(tmp_path):
    fs = files(tmp_path, [
        ("P", "use rule R as R_P with:\n    params: t=1\n"),
        ("C", "use rule R as R_C with:\n    params: t=2\n"),
    ])
    p = analyze(fs)
    assert len(p.problems) == 1 and "Competing overrides of rule 'R'" in p.problems[0]
    assert "'R_C'" in p.problems[0] and "'R_P'" in p.problems[0]
    fs = files(tmp_path, [
        ("P", "use rule R as R_P with:\n    params: t=1\n"),
        ("C", "#: @supersedes: R_P\nuse rule R as R_C with:\n    params: t=2\n"),
    ])
    p = analyze(fs)
    assert not p.problems and p.ruleorder_groups() == [["R_C", "R_P", "R"]]


def test_suffix_handlers_and_duplicates(tmp_path):
    fs = files(tmp_path, [
        ("C", "use rule R as R_X with:\n    params: t=2\nrule new_one:\n    output: 'a'\nonsuccess:\n    pass\n"),
    ])
    probs = "\n".join(analyze(fs).problems)
    assert "must end with '_C'" in probs and "'onsuccess:' is not allowed" in probs
    fs = files(tmp_path, [("P", "use rule R as R_P with:\n  params: t=1\n"), ("C", "use rule R_P as R_P with:\n  params: t=1\n")])
    assert any("already defined" in x for x in analyze(fs).problems)


def test_copied_blocks_skip_suffix_check(tmp_path):
    text = (
        "# >>> snakemolt: copied from workflow/rules/P.smk\n"
        "use rule R as R_P with:\n    params: t=1\n"
        "# <<< snakemolt\n"
        "use rule R_P as R_F with:\n    params: t=2\n"
    )
    p = analyze(files(tmp_path, [("F", text)]))
    assert not p.problems and p.ruleorder_groups() == [["R_F", "R_P", "R"]]


def test_frozen_rules_text_flattens_earlier_copies(make_project):
    from snakemolt.overrides import FROZEN_BLOCK_END, FROZEN_BLOCK_START, copied_ranges, frozen_rules_text

    p = make_project()
    rules = p.rules_dir
    rules.mkdir(parents=True, exist_ok=True)
    # gp was frozen earlier: its file already holds a block copied from root.smk
    (rules / "gp.smk").write_text(
        "#: @module: Rule overrides of analysis gp.\n\n"
        f"{FROZEN_BLOCK_START}workflow/rules/root.smk\nuse rule R as R_root with:\n    params: a=1\n{FROZEN_BLOCK_END}\n\n"
        "use rule R_root as R_gp with:\n    params: a=2\n"
    )
    (rules / "kid.smk").write_text("#: @module: Rule overrides of analysis kid.\n\nuse rule R_gp as R_kid with:\n    params: a=3\n")
    files = [("gp", rules / "gp.smk"), ("kid", rules / "kid.smk")]
    text = frozen_rules_text(p, "kid", files, "gp")
    assert text.startswith("#: @module: Rule overrides of analysis kid.\n")
    starts = [l for l in text.splitlines() if l.startswith(FROZEN_BLOCK_START)]
    assert starts == [FROZEN_BLOCK_START + "workflow/rules/gp.smk",
                      FROZEN_BLOCK_START + "workflow/rules/root.smk",
                      FROZEN_BLOCK_START + "workflow/rules/gp.smk"]
    assert len(copied_ranges(text)) == 3
    # order is kept: root's version, then gp's, then kid's own
    assert text.index("as R_root") < text.index("as R_gp") < text.index("as R_kid")
    (rules / "kid.smk").write_text(text)
    plan = analyze([("kid", rules / "kid.smk")])
    assert plan.problems == []
    assert [v.name for v in plan.versions["R"]] == ["R_root", "R_gp", "R_kid"]


def test_frozen_rules_text_nothing_to_copy(make_project):
    from snakemolt.overrides import frozen_rules_text

    p = make_project()
    assert frozen_rules_text(p, "solo", [], None) is None


def test_block_text_includes_multiline_strings_at_column_zero():
    from snakemolt.overrides import block_text

    text = ('rule a_k:\n    output: "x"\n    shell:\n        """\necho one > {output}\n"""\n\n'
            'rule b_k:\n    shell: "true"\n')
    block = block_text(text, 1)
    assert "echo one" in block and "rule b_k" not in block


def test_block_text_stops_before_the_next_rules_documentation():
    from snakemolt.overrides import block_text

    text = ('#: @summary: a\nrule a_k:\n    shell: "a"\n#: @summary: b\nrule b_k:\n    shell: "b"\n')
    assert block_text(text, 2) == 'rule a_k:\n    shell: "a"\n'
    assert block_text(text, 5) == 'rule b_k:\n    shell: "b"\n'


def test_block_text_tracks_bracket_and_fstring_depth_at_col0():
    from snakemolt.overrides import block_text, fingerprint

    base = (
        'rule extra_a:\n'
        '    output: "results/extra.txt"\n'
        '    shell:\n'
        '        (\n'
        '"echo {color} > {{output}}"\n'
        ')\n'
        '\n'
        '#: @summary: next rule\n'
        'rule next_a:\n'
        '    shell: "true"\n'
    )
    red = base.format(color="red")
    blue = base.format(color="blue")
    b_red, b_blue = block_text(red, 1), block_text(blue, 1)
    assert "echo red" in b_red and "rule next_a" not in b_red and "@summary" not in b_red
    assert b_red.rstrip().endswith(")")
    assert fingerprint(b_red) != fingerprint(b_blue)

    fstr = (
        'rule f_a:\n'
        '    params:\n'
        '        s=f"""\n'
        'line {1}\n'
        '"""\n'
        'rule g_a:\n'
        '    shell: "true"\n'
    )
    b_f = block_text(fstr, 1)
    assert "line {1}" in b_f and '"""' in b_f and "rule g_a" not in b_f


def test_block_text_handles_indented_rules_and_backslash_continuation():
    from snakemolt.overrides import block_text

    indented = (
        'if config.get("use_a"):\n'
        '    use rule count_words as count_words_a with:\n'
        '        params:\n'
        '            n=1\n'
        '    rule extra_a:\n'
        '        output: "results/extra.txt"\n'
        '        shell: "touch {output}"\n'
        'else:\n'
        '    pass\n'
    )
    b1 = block_text(indented, 2)
    assert "n=1" in b1 and "rule extra_a" not in b1
    b2 = block_text(indented, 5)
    assert "touch {output}" in b2 and "else:" not in b2

    backslash = (
        'rule a:\n'
        '    params: x = 1 + \\\n'
        '2\n'
        '    output: "y"\n'
        'rule b:\n'
        '    shell: "true"\n'
    )
    ba = block_text(backslash, 1)
    assert "2" in ba and 'output: "y"' in ba and "rule b" not in ba


def test_block_text_keeps_multiline_string_closing_line_starting_with_hash():
    from snakemolt.overrides import block_text

    text = (
        'rule a_k:\n'
        '    output: "x"\n'
        '    shell: """echo hi\n'
        '# done"""\n'
        '# comment for b\n'
        'rule b_k:\n'
        '    shell: "true"\n'
    )
    ba = block_text(text, 1)
    assert '# done"""' in ba and "# comment for b" not in ba and "rule b_k" not in ba


def test_block_text_nested_if_with_col0_string_and_outer_dedent():
    from snakemolt.overrides import block_text, fingerprint

    tmpl = (
        'if True:\n'
        '    if True:\n'
        '        rule extra_base:\n'
        '            output: "results/extra.txt"\n'
        '            shell:\n'
        '                (\n'
        '"echo {color} > {{output}}"\n'
        '                )\n'
        '    label = "case"\n'
    )
    br = block_text(tmpl.format(color="red"), 3)
    bb = block_text(tmpl.format(color="blue"), 3)
    assert "echo red" in br and 'label = "case"' not in br
    assert fingerprint(br) != fingerprint(bb)
