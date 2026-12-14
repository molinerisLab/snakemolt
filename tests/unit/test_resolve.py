import pytest

from snakemolt.errors import SnakemoltError
from snakemolt.resolve import chain, deep_merge, resolve


def test_deep_merge_maps_recursive_lists_replaced():
    base = {"a": {"b": 1, "c": [1, 2]}, "d": 1}
    out = deep_merge(base, {"a": {"c": [3]}, "e": None})
    assert out == {"a": {"b": 1, "c": [3]}, "d": 1, "e": None}
    assert base == {"a": {"b": 1, "c": [1, 2]}, "d": 1}  # unchanged


def test_scalar_replaced_by_map_and_back():
    assert deep_merge({"a": 1}, {"a": {"x": 1}}) == {"a": {"x": 1}}
    assert deep_merge({"a": {"x": 1}}, {"a": 2}) == {"a": 2}


def test_live_root_over_defaults(make_project):
    p = make_project({"config/airway.yaml": "align: {star: {mode: twopass}}\n"})
    r = resolve(p, "airway")
    assert r.config["align"] == {"aligner": "star", "star": {"mode": "twopass", "overhang": 100}}
    assert r.chain == ["airway"] and r.base == "defaults" and not r.frozen
    assert r.origins[("align", "star", "mode")] == "analysis:airway"
    assert r.origins[("align", "star", "overhang")] == "defaults"


def test_live_child_follows_parent(make_project):
    p = make_project({
        "config/airway.yaml": "DGE: {fdr: 0.1}\n",
        "config/airway_fdr001.yaml": "parent: airway\nDGE: {fdr: 0.01}\n",
        "config/airway_fdr001_x.yaml": "parent: airway_fdr001\nDGE: {tools: [edger]}\n",
    })
    r = resolve(p, "airway_fdr001_x")
    assert r.chain == ["airway", "airway_fdr001", "airway_fdr001_x"]
    assert r.config["DGE"] == {"fdr": 0.01, "tools": ["edger"]}
    assert r.origins[("DGE", "fdr")] == "analysis:airway_fdr001"
    assert "parent" not in r.config and r.parent == "airway_fdr001"


def test_frozen_ignores_defaults_and_parent(make_project):
    p = make_project({
        "config/airway.yaml": "DGE: {fdr: 0.1}\n",
        "config/old.yaml": "frozen_from: airway\nDGE: {fdr: 0.2}\n",
    })
    r = resolve(p, "old")
    assert r.config == {"DGE": {"fdr": 0.2}}
    assert r.frozen and r.frozen_from == "airway" and r.base == "frozen:old"


def test_child_of_frozen_starts_from_snapshot(make_project):
    p = make_project({
        "config/old.yaml": "frozen_from: null\nDGE: {fdr: 0.2, tools: [x]}\n",
        "config/kid.yaml": "parent: old\nDGE: {fdr: 0.3}\n",
    })
    r = resolve(p, "kid")
    assert r.config == {"DGE": {"fdr": 0.3, "tools": ["x"]}}
    assert r.chain == ["old", "kid"] and r.base == "frozen:old"


def test_cli_applied_last_and_flags_divergence(make_project):
    p = make_project({"config/a.yaml": "DGE: {fdr: 0.1}\n"})
    r = resolve(p, "a", cli={"DGE": {"fdr": 0.5}})
    assert r.config["DGE"]["fdr"] == 0.5 and r.divergent
    assert r.origins[("DGE", "fdr")] == "cli"


def test_missing_parent_and_cycle(make_project):
    p = make_project({"config/a.yaml": "parent: nope\n"})
    with pytest.raises(SnakemoltError, match="names parent 'nope'"):
        resolve(p, "a")
    p = make_project({"config/a.yaml": "parent: b\n", "config/b.yaml": "parent: a\n"})
    with pytest.raises(SnakemoltError, match="Cycle"):
        chain(p, "a")


def test_both_reserved_keys_is_error(make_project):
    p = make_project({"config/a.yaml": "parent: b\nfrozen_from: b\n"})
    with pytest.raises(SnakemoltError, match="both"):
        resolve(p, "a")


def test_unknown_analysis(make_project):
    with pytest.raises(SnakemoltError, match="does not exist"):
        resolve(make_project(), "zzz")
