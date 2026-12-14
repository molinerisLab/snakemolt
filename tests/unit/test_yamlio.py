from snakemolt import yamlio


def test_render_preserving_keeps_comments():
    old = "# analysis airway\nDGE:\n  fdr: 0.05  # agreed with Ivan\n  tools: [edger]\nold: 1\n"
    new = {"DGE": {"fdr": 0.01, "tools": ["edger"]}, "align": {"aligner": "star"}}
    text = yamlio.render_preserving(old, new)
    assert "# analysis airway" in text and "# agreed with Ivan" in text
    assert yamlio.loads(text) == new


def test_render_preserving_falls_back_on_yaml11_mismatch():
    # "yes" is a string here; a YAML 1.2 writer would emit it bare, which PyYAML reads as True.
    new = {"flag": "yes", "n": 1}
    text = yamlio.render_preserving("flag: no\nn: 1\n", new)
    assert yamlio.loads(text) == new


def test_empty_file_is_empty_mapping(tmp_path):
    f = tmp_path / "a.yaml"
    f.write_text("# only a comment\n")
    assert yamlio.load(f) == {}
