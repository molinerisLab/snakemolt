import pytest

from snakemolt.errors import SnakemoltError
from snakemolt.resolve import chain, deep_merge, resolve


def test_deep_merge_maps_recursive_lists_replaced():
    base = {"a": {"b": 1, "c": [1, 2]}, "d": 1}
    merged_config = deep_merge(base, {"a": {"c": [3]}, "e": None})
    assert merged_config == {"a": {"b": 1, "c": [3]}, "d": 1, "e": None}
    assert base == {"a": {"b": 1, "c": [1, 2]}, "d": 1}  # unchanged


def test_scalar_replaced_by_map_and_back():
    assert deep_merge({"a": 1}, {"a": {"x": 1}}) == {"a": {"x": 1}}
    assert deep_merge({"a": {"x": 1}}, {"a": 2}) == {"a": 2}


def test_live_root_over_defaults(make_project):
    project = make_project({"config/airway.yaml": "align: {star: {mode: twopass}}\n"})
    resolved = resolve(project, "airway")
    assert resolved.config["align"] == {"aligner": "star", "star": {"mode": "twopass", "overhang": 100}}
    assert resolved.chain == ["airway"] and resolved.base == "defaults" and not resolved.frozen
    assert resolved.origins[("align", "star", "mode")] == "analysis:airway"
    assert resolved.origins[("align", "star", "overhang")] == "defaults"


def test_live_child_follows_parent(make_project):
    project = make_project(
        {
            "config/airway.yaml": "DGE: {fdr: 0.1}\n",
            "config/airway_fdr001.yaml": "parent: airway\nDGE: {fdr: 0.01}\n",
            "config/airway_fdr001_x.yaml": "parent: airway_fdr001\nDGE: {tools: [edger]}\n",
        }
    )
    resolved = resolve(project, "airway_fdr001_x")
    assert resolved.chain == ["airway", "airway_fdr001", "airway_fdr001_x"]
    assert resolved.config["DGE"] == {"fdr": 0.01, "tools": ["edger"]}
    assert resolved.origins[("DGE", "fdr")] == "analysis:airway_fdr001"
    assert "parent" not in resolved.config and resolved.parent == "airway_fdr001"


def test_frozen_ignores_defaults_and_parent(make_project):
    project = make_project(
        {
            "config/airway.yaml": "DGE: {fdr: 0.1}\n",
            "config/old.yaml": "frozen_from: airway\nDGE: {fdr: 0.2}\n",
        }
    )
    resolved = resolve(project, "old")
    assert resolved.config == {"DGE": {"fdr": 0.2}}
    assert resolved.frozen and resolved.frozen_from == "airway" and resolved.base == "frozen:old"


def test_child_of_frozen_starts_from_snapshot(make_project):
    project = make_project(
        {
            "config/old.yaml": "frozen_from: null\nDGE: {fdr: 0.2, tools: [x]}\n",
            "config/kid.yaml": "parent: old\nDGE: {fdr: 0.3}\n",
        }
    )
    resolved = resolve(project, "kid")
    assert resolved.config == {"DGE": {"fdr": 0.3, "tools": ["x"]}}
    assert resolved.chain == ["old", "kid"] and resolved.base == "frozen:old"


def test_cli_applied_last_and_flags_divergence(make_project):
    project = make_project({"config/a.yaml": "DGE: {fdr: 0.1}\n"})
    resolved = resolve(project, "a", cli={"DGE": {"fdr": 0.5}})
    assert resolved.config["DGE"]["fdr"] == 0.5 and resolved.divergent
    assert resolved.origins[("DGE", "fdr")] == "cli"


def test_missing_parent_and_cycle(make_project):
    project = make_project({"config/a.yaml": "parent: nope\n"})
    with pytest.raises(SnakemoltError, match="names parent 'nope'"):
        resolve(project, "a")
    project = make_project({"config/a.yaml": "parent: b\n", "config/b.yaml": "parent: a\n"})
    with pytest.raises(SnakemoltError, match="Cycle"):
        chain(project, "a")


def test_both_reserved_keys_is_error(make_project):
    project = make_project({"config/a.yaml": "parent: b\nfrozen_from: b\n"})
    with pytest.raises(SnakemoltError, match="both"):
        resolve(project, "a")


def test_unknown_analysis(make_project):
    with pytest.raises(SnakemoltError, match="does not exist"):
        resolve(make_project(), "zzz")


def test_rejects_non_string_mapping_keys_recursively(make_project):
    project = make_project({"config/a.yaml": "modes:\n  1: first\n  '1': same\n"})
    with pytest.raises(SnakemoltError, match=r"config/a\.yaml at /modes.*must be a string"):
        resolve(project, "a")
    boolean_key_project = make_project({"config/a.yaml": "modes:\n  - {true: enabled}\n"})
    with pytest.raises(SnakemoltError, match=r"config/a\.yaml at /modes/0.*must be a string.*'true'"):
        resolve(boolean_key_project, "a")
    invalid_defaults_project = make_project({"config/defaults.yaml": "modes:\n  1: x\n", "config/a.yaml": "{}\n"})
    with pytest.raises(SnakemoltError, match=r"config/defaults\.yaml at /modes.*must be a string"):
        resolve(invalid_defaults_project, "a")
    cli_project = make_project({"config/a.yaml": "{}\n"})
    with pytest.raises(SnakemoltError, match=r"--config/--configfile at /modes.*must be a string"):
        resolve(cli_project, "a", cli={"modes": {1: "x"}})


@pytest.mark.parametrize("value", ["2026-12-15", "2026-12-15T00:00:00Z", ".nan", ".inf", "!!binary YQ=="])
def test_rejects_lossy_config_values(make_project, value):
    project = make_project({"config/a.yaml": f"modes: [{{x: {value}}}]\n"})
    with pytest.raises(SnakemoltError, match=r"config/a.yaml at /modes/0/x: .*quote"):
        resolve(project, "a")
    project.analysis_file("a").write_text(f'modes: [{{x: "{value}"}}]\n')
    assert resolve(project, "a").config["modes"][0]["x"] == value
