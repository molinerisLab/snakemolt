from pathlib import Path

from snakemolt.overrides import OverridePlan, Version, analyze
from snakemolt.scan import scan_text


def write_rule_files(tmp_path, spec):
    rule_files = []
    for name, text in spec:
        rules_path = tmp_path / f"{name}.smk"
        rules_path.write_text(text)
        rule_files.append((name, rules_path))
    return rule_files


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
    scan_result = scan_text(text)
    assert [
        (use_rule.base, use_rule.new, use_rule.with_, use_rule.module) for use_rule in scan_result.use_rules
    ] == [("R_P", "R_C", True, None), ("*", "m_*", False, "m")]
    assert scan_result.use_rules[0].doc == {"summary": "x", "supersedes": "R_P"}
    assert [rule.name for rule in scan_result.rules] == [
        "extra_C"
    ]  # the one inside the triple-quoted string is skipped
    assert scan_result.handlers == [("onstart", 15)]


def test_chain_versions_and_ruleorder(tmp_path):
    rule_files = write_rule_files(
        tmp_path,
        [
            ("P", "use rule R as R_P with:\n    params: t=1\n"),
            ("C", "use rule R_P as R_C with:\n    params: t=2\n"),
        ],
    )
    override_plan = analyze(rule_files)
    assert not override_plan.problems
    assert override_plan.ruleorder_groups() == [["R_C", "R_P", "R"]]
    assert override_plan.newest("R") == "R_C"


def test_competing_override_is_reported_and_supersedes_resolves(tmp_path):
    rule_files = write_rule_files(
        tmp_path,
        [
            ("P", "use rule R as R_P with:\n    params: t=1\n"),
            ("C", "use rule R as R_C with:\n    params: t=2\n"),
        ],
    )
    override_plan = analyze(rule_files)
    assert len(override_plan.problems) == 1 and "Competing overrides of rule 'R'" in override_plan.problems[0]
    assert "'R_C'" in override_plan.problems[0] and "'R_P'" in override_plan.problems[0]
    rule_files = write_rule_files(
        tmp_path,
        [
            ("P", "use rule R as R_P with:\n    params: t=1\n"),
            ("C", "#: @supersedes: R_P\nuse rule R as R_C with:\n    params: t=2\n"),
        ],
    )
    override_plan = analyze(rule_files)
    assert not override_plan.problems and override_plan.ruleorder_groups() == [["R_C", "R_P", "R"]]


def test_suffix_handlers_and_duplicates(tmp_path):
    rule_files = write_rule_files(
        tmp_path,
        [
            (
                "C",
                "use rule R as R_X with:\n    params: t=2\nrule new_one:\n    output: 'a'\nonsuccess:\n    pass\n",
            ),
        ],
    )
    problems = "\n".join(analyze(rule_files).problems)
    assert "must end with '_C'" in problems and "'onsuccess:' is not allowed" in problems
    rule_files = write_rule_files(
        tmp_path,
        [
            ("P", "use rule R as R_P with:\n  params: t=1\n"),
            ("C", "use rule R_P as R_P with:\n  params: t=1\n"),
        ],
    )
    assert any("already defined" in problem for problem in analyze(rule_files).problems)


def test_copied_blocks_skip_suffix_check(tmp_path):
    text = (
        "# >>> snakemolt: copied from workflow/rules/P.smk\n"
        "use rule R as R_P with:\n    params: t=1\n"
        "# <<< snakemolt\n"
        "use rule R_P as R_F with:\n    params: t=2\n"
    )
    override_plan = analyze(write_rule_files(tmp_path, [("F", text)]))
    assert not override_plan.problems and override_plan.ruleorder_groups() == [["R_F", "R_P", "R"]]


def test_frozen_rules_text_flattens_earlier_copies(make_project):
    from snakemolt.overrides import FROZEN_BLOCK_END, FROZEN_BLOCK_START, copied_ranges, frozen_rules_text

    project = make_project()
    rules = project.rules_dir
    rules.mkdir(parents=True, exist_ok=True)
    # gp was frozen earlier: its file already holds a block copied from root.smk
    (rules / "gp.smk").write_text(
        "#: @module: Rule overrides of analysis gp.\n\n"
        f"{FROZEN_BLOCK_START}workflow/rules/root.smk\nuse rule R as R_root with:\n    params: a=1\n{FROZEN_BLOCK_END}\n\n"
        "use rule R_root as R_gp with:\n    params: a=2\n"
    )
    (rules / "kid.smk").write_text("#: @module: Rule overrides of analysis kid.\n\nuse rule R_gp as R_kid with:\n    params: a=3\n")
    rule_files = [("gp", rules / "gp.smk"), ("kid", rules / "kid.smk")]
    text = frozen_rules_text(project, "kid", rule_files, "gp")
    assert text.startswith("#: @module: Rule overrides of analysis kid.\n")
    starts = [line for line in text.splitlines() if line.startswith(FROZEN_BLOCK_START)]
    assert starts == [FROZEN_BLOCK_START + "workflow/rules/gp.smk",
                      FROZEN_BLOCK_START + "workflow/rules/root.smk",
                      FROZEN_BLOCK_START + "workflow/rules/gp.smk"]
    assert len(copied_ranges(text)) == 3
    # order is kept: root's version, then gp's, then kid's own
    assert text.index("as R_root") < text.index("as R_gp") < text.index("as R_kid")
    (rules / "kid.smk").write_text(text)
    plan = analyze([("kid", rules / "kid.smk")])
    assert plan.problems == []
    assert [version.name for version in plan.versions["R"]] == ["R_root", "R_gp", "R_kid"]


def test_frozen_rules_text_nothing_to_copy(make_project):
    from snakemolt.overrides import frozen_rules_text

    project = make_project()
    assert frozen_rules_text(project, "solo", [], None) is None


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
    red_block, blue_block = block_text(red, 1), block_text(blue, 1)
    assert "echo red" in red_block and "rule next_a" not in red_block and "@summary" not in red_block
    assert red_block.rstrip().endswith(")")
    assert fingerprint(red_block) != fingerprint(blue_block)

    formatted_rule = 'rule f_a:\n    params:\n        s=f"""\nline {1}\n"""\nrule g_a:\n    shell: "true"\n'
    formatted_block = block_text(formatted_rule, 1)
    assert "line {1}" in formatted_block and '"""' in formatted_block and "rule g_a" not in formatted_block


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
    first_block = block_text(indented, 2)
    assert "n=1" in first_block and "rule extra_a" not in first_block
    second_block = block_text(indented, 5)
    assert "touch {output}" in second_block and "else:" not in second_block

    backslash = (
        'rule a:\n'
        '    params: x = 1 + \\\n'
        '2\n'
        '    output: "y"\n'
        'rule b:\n'
        '    shell: "true"\n'
    )
    first_rule_block = block_text(backslash, 1)
    assert "2" in first_rule_block and 'output: "y"' in first_rule_block and "rule b" not in first_rule_block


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
    first_rule_block = block_text(text, 1)
    assert (
        '# done"""' in first_rule_block
        and "# comment for b" not in first_rule_block
        and "rule b_k" not in first_rule_block
    )


def test_block_text_nested_if_with_col0_string_and_outer_dedent():
    from snakemolt.overrides import block_text, fingerprint

    rule_template = (
        "if True:\n"
        "    if True:\n"
        "        rule extra_base:\n"
        '            output: "results/extra.txt"\n'
        "            shell:\n"
        "                (\n"
        '"echo {color} > {{output}}"\n'
        "                )\n"
        '    label = "case"\n'
    )
    red_block = block_text(rule_template.format(color="red"), 3)
    blue_block = block_text(rule_template.format(color="blue"), 3)
    assert "echo red" in red_block and 'label = "case"' not in red_block
    assert fingerprint(red_block) != fingerprint(blue_block)


def test_settings_follow_what_each_override_extends(tmp_path):
    rules_file = tmp_path / "rules.smk"
    versions = [
        Version("r_a", "a", rules_file, 1, extends="r"),
        Version("r_b", "b", rules_file, 1, extends="r_a"),
        Version("r_c", "c", rules_file, 1, extends="r", supersedes="r_b"),
    ]
    override_plan = OverridePlan(versions={"r": versions})
    for settings, expected in [
        ({"r": 4}, {"r": 4, "r_a": 4, "r_b": 4, "r_c": 4}),
        ({"r_a": 2}, {"r_a": 2, "r_b": 2}),  # c replaces b's version without building on it
        ({"r": 4, "r_a": 2}, {"r": 4, "r_a": 2, "r_b": 2, "r_c": 4}),
        ({"other": 1}, {"other": 1}),
    ]:
        override_plan.pass_on_settings(settings)
        assert settings == expected
