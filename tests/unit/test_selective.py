"""Unit tests for JSON Pointer parsing and selective request normalization."""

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
    promotion_request = build_request("C", target="A", configs=["/stats/top_n", "/count/min_length"])
    assert promotion_request.config_paths == (("stats", "top_n"), ("count", "min_length"))
