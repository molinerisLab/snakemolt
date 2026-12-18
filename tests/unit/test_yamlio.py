from snakemolt import yamlio


def test_render_preserving_keeps_comments():
    original_yaml = "# analysis airway\nDGE:\n  fdr: 0.05  # agreed with Ivan\n  tools: [edger]\nold: 1\n"
    updated_config = {"DGE": {"fdr": 0.01, "tools": ["edger"]}, "align": {"aligner": "star"}}
    text = yamlio.render_preserving(original_yaml, updated_config)
    assert "# analysis airway" in text and "# agreed with Ivan" in text
    assert yamlio.loads(text) == updated_config


def test_render_preserving_falls_back_on_yaml11_mismatch():
    # "yes" is a string here; a YAML 1.2 writer would emit it bare, which PyYAML reads as True.
    updated_config = {"flag": "yes", "n": 1}
    text = yamlio.render_preserving("flag: no\nn: 1\n", updated_config)
    assert yamlio.loads(text) == updated_config


def test_empty_file_is_empty_mapping(tmp_path):
    yaml_path = tmp_path / "a.yaml"
    yaml_path.write_text("# only a comment\n")
    assert yamlio.load(yaml_path) == {}


def test_duplicate_keys_rejected_and_merge_preserved():
    import pytest

    from snakemolt.errors import SnakemoltError

    with pytest.raises(SnakemoltError, match=r"duplicate key 'a'.*line 1"):
        yamlio.loads("a: 1\na: 2\n", source="cfg.yaml")
    with pytest.raises(SnakemoltError, match=r"duplicate key 'x'.*line 2"):
        yamlio.loads("outer:\n  x: 1\n  x: 2\n", source="cfg.yaml")
    # YAML merge key with an explicit override still works
    merged = yamlio.loads("base: &b\n  x: 1\n  y: 2\nchild:\n  <<: *b\n  x: 9\n")
    assert merged["child"] == {"x": 9, "y": 2}
    # true and 1 collide in a Python dict, so rejecting them avoids silently dropping one
    with pytest.raises(SnakemoltError, match=r"duplicate key"):
        yamlio.loads("true: a\n1: b\n")
    # duplicate explicit keys inside a YAML << merge source are also rejected
    with pytest.raises(SnakemoltError, match=r"duplicate key 'top_n'"):
        yamlio.loads("stats:\n  <<: {top_n: 2, top_n: 7}\n", source="cfg.yaml")
    with pytest.raises(SnakemoltError, match=r"duplicate key 'a'"):
        yamlio.loads("stats:\n  <<:\n    - {a: 1, a: 2}\n    - {b: 3}\n", source="cfg.yaml")
    with pytest.raises(SnakemoltError, match=r"duplicate key 'k'"):
        yamlio.loads("stats:\n  <<:\n    inner: {k: 1, k: 2}\n", source="cfg.yaml")
    # sequence of merges where first mapping overrides second (no internal duplicates) is valid
    merged_sequence = yamlio.loads("a: &a {x: 1}\nb: &b {x: 2, y: 3}\nc:\n  <<: [*a, *b]\n")
    assert merged_sequence["c"] == {"x": 1, "y": 3}
    # valid chained merges (base -> tuned -> stats) must not false-positive after flattening
    chained = yamlio.loads(
        "baseline: &base {top_n: 5, keep: 1}\n"
        "tuned: &tuned {<<: *base, top_n: 2}\n"
        "stats: {<<: *tuned}\n"
    )
    assert chained["tuned"] == {"top_n": 2, "keep": 1}
    assert chained["stats"] == {"top_n": 2, "keep": 1}
    # explicit duplicate alongside a chained merge is still rejected
    with pytest.raises(SnakemoltError, match=r"duplicate key 'top_n'"):
        yamlio.loads(
            "baseline: &base {top_n: 5}\n"
            "tuned: &tuned {<<: *base, top_n: 2}\n"
            "stats: {<<: *tuned, top_n: 3, top_n: 4}\n"
        )


def test_values_equal_distinguishes_bool_from_int():
    assert not yamlio.values_equal(True, 1)
    assert not yamlio.values_equal(False, 0)
    assert not yamlio.values_equal({"a": [True]}, {"a": [1]})
    assert yamlio.values_equal({"a": [True, 1]}, {"a": [True, 1]})
    text = yamlio.render_preserving("flag: 1\n", {"flag": True})
    parsed = yamlio.loads(text)
    assert type(parsed["flag"]) is bool and parsed["flag"] is True


def test_values_equal_and_render_preserving_distinguish_bool_and_int_dict_keys():
    assert not yamlio.values_equal({True: "x"}, {1: "x"})
    assert not yamlio.values_equal({False: "x"}, {0: "x"})
    assert yamlio.values_equal({True: "x", 2: "y"}, {True: "x", 2: "y"})
    text = yamlio.render_preserving("true: x  # comment\n", {1: "x"})
    parsed = yamlio.loads(text)
    keys = list(parsed.keys())
    assert len(keys) == 1 and type(keys[0]) is int and keys[0] == 1 and parsed[1] == "x"


def test_inspection_flow_preserves_trailing_ellipsis():
    from snakemolt.inspection import _yaml_flow

    assert _yaml_flow("wait...") == "wait..."
    assert _yaml_flow("...") == "'...'"
    assert _yaml_flow(None) == "null"
    assert _yaml_flow(42) == "42"
