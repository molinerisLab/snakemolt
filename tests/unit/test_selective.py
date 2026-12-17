"""Unit tests for JSON Pointer parsing, VirtualFS, selective request normalization and rule merging."""

import pytest

from snakemolt.errors import SnakemoltError
from snakemolt.resolve import parse_pointer, pointer


def test_parse_pointer_roundtrip_and_rejections():
    assert parse_pointer("/stats/top_n") == ("stats", "top_n")
    assert parse_pointer("/a~1b/c~0d") == ("a/b", "c~d")
    assert parse_pointer("/~01") == ("~1",)  # ~1 decoded before ~0
    assert pointer(parse_pointer("/a~1b/c~0d/~01")) == "/a~1b/c~0d/~01"

    for invalid_pointer in ("", "/", "stats/top_n", "/a~", "/a~2b", "/parent", "/parent/x", "/frozen_from", "/a~b"):
        with pytest.raises(SnakemoltError):
            parse_pointer(invalid_pointer)


def test_selective_request_rejects_empty_duplicates_and_overlaps():
    from snakemolt.selective import build_request

    with pytest.raises(SnakemoltError, match=r"(?i)at least one|selector|empty"):
        build_request("C", target="B")
    with pytest.raises(SnakemoltError, match=r"(?i)duplicate"):
        build_request("C", configs=["/stats/top_n", "/stats/top_n"])
    with pytest.raises(SnakemoltError, match=r"(?i)overlap"):
        build_request("C", configs=["/stats", "/stats/top_n"])
    with pytest.raises(SnakemoltError, match=r"(?i)duplicate"):
        build_request("C", rules=["stats_top_words", "stats_top_words"])
    with pytest.raises(SnakemoltError, match=r"(?i)duplicate"):
        build_request("C", scripts=["stats_top_words", "stats_top_words"])
    # Rule and script with the same root CAN be selected together.
    promotion_request = build_request("C", target="A", rules=["stats_top_words"], scripts=["stats_top_words"])
    assert len(promotion_request.selectors) == 2


def test_virtual_fs_distinguishes_empty_and_absent(make_project):
    from snakemolt import overrides
    from snakemolt.resolve import resolve
    from snakemolt.selective import VirtualFS

    project = make_project(
        {
            "config/A.yaml": "{}\n",
            "workflow/rules/A.smk": "#: @module: A\n\nrule extra_A:\n    output: 'x'\n",
        }
    )
    virtual_files = VirtualFS(project)
    rules_path = project.rules_file("A")
    assert virtual_files.exists(rules_path)
    virtual_files.write_text(rules_path, "")
    assert virtual_files.exists(rules_path) and virtual_files.read_text(rules_path) == ""
    virtual_files.delete(rules_path)
    assert not virtual_files.exists(rules_path)
    resolved = resolve(project, "A", loader=virtual_files.loader())
    assert overrides.chain_files(project, resolved, texts=virtual_files.rule_texts()) == []


def test_extract_and_merge_rule_statements():
    from snakemolt.selective import extract_declaration, merge_with_blocks

    text = (
        "#: @module: Rule overrides of analysis C.\n"
        "\n"
        "def helper(x):\n"
        "    return x + 1\n"
        "\n"
        "#:\n"
        "#: @summary: keep top 2\n"
        "#:\n"
        "use rule stats_top_words as stats_top_words_C with:\n"
        "    params:\n"
        "        n=2,\n"
        "\n"
        "rule keep_C:\n"
        '    output: "keep_C.txt"\n'
        '    shell: """\n'
        "echo stats_top_words_C > {output}\n"
        '"""\n'
    )
    span = extract_declaration(text, 9)
    assert span.start_line == 6 and span.end_line == 12
    assert "#: @summary: keep top 2" in span.text
    assert "n=2" in span.text
    assert "helper" not in span.text and "keep_C" not in span.text

    # Disjoint directive merge and pure-keyword params merge.
    base_block = "use rule stats_top_words as stats_top_words_B with:\n    params:\n        n=3,\n        k=1,\n"
    override_block = (
        "use rule stats_top_words_B as stats_top_words_C with:\n    params:\n        n=2,\n    threads: 2\n"
    )
    merged = merge_with_blocks(base_block, override_block)
    assert merged is not None
    assert "n=2" in merged and "k=1" in merged and "threads: 2" in merged and "n=3" not in merged

    # Complex / positional / overlapping input refuses safely.
    base_with_input = "use rule stats_top_words as stats_top_words_B with:\n    input: 'a'\n"
    override_with_input = "use rule stats_top_words_B as stats_top_words_C with:\n    input: 'b'\n"
    assert merge_with_blocks(base_with_input, override_with_input) is None

    positional_override = "use rule stats_top_words_B as stats_top_words_C with:\n    params:\n        10,\n"
    assert merge_with_blocks(base_block, positional_override) is None

    # Critical #1: comments between directives must never be silently dropped.
    commented_base = (
        "use rule stats_top_words as stats_top_words_B with:\n"
        "    # keep this rationale comment\n"
        "    params:\n"
        "        n=3,\n"
    )
    assert merge_with_blocks(commented_base, override_block) is None
    commented_override = (
        "use rule stats_top_words_B as stats_top_words_C with:\n    # child comment\n    threads: 2\n"
    )
    assert merge_with_blocks(base_block, commented_override) is None

    # Critical #1: multiline triple-quoted string inside params must not lose leading indentation.
    multiline_base = (
        "use rule stats_top_words as stats_top_words_B with:\n"
        "    params:\n"
        '        hdr="""line1\n'
        "    indented\n"
        '""",\n'
    )
    ml_merged = merge_with_blocks(multiline_base, override_block)
    assert ml_merged is None or "\n    indented\n" in ml_merged
