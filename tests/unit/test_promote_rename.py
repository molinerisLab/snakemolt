from snakemolt.promote import _rename


def test_rename_in_indented_ruleorder_and_localrules_blocks():
    text = 'ruleorder:\n    a_kid > a\n\nlocalrules:\n    a_kid,\n    other\n\nrule x:\n    output: "a_kid.txt"\n'
    out = _rename(text, {"a_kid": "a_par"})
    assert "ruleorder:\n    a_par > a\n" in out and "localrules:\n    a_par,\n" in out
    assert 'output: "a_kid.txt"' in out
