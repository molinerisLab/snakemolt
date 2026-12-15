import os
import pytest

pytestmark = pytest.mark.integration


def test_new_run_inside_and_via_cli_give_same_records(example):
    p = example
    p.sm("new", "airway")
    p.commit()
    p.snakemake("airway")
    assert "the\t5" in p.read("results/airway/results/stats/top_words.tsv")
    # plain snakemake from the root, with nothing to do: no new record
    r = p.sm("run", "airway", "-c1")
    assert "Nothing to be done" in r.stderr + r.stdout
    recs = p.records("airway")
    assert len(recs) == 1
    rec = recs[0]
    assert rec["outcome"] == "succeeded" and rec["mode"] == "normal" and not rec["divergent"]
    assert rec["git"]["dirty"] is False and rec["git"]["commit"]
    states = {w["path"]: w["state"] for w in rec["writers"]}
    assert states["results/stats/top_words.tsv"] == "recorded"
    assert states["results/count/s1.counts.tsv"] == "recorded"

    # the same run through the wrapper writes an equivalent record
    p.sm("run", "airway", "-c1", "--forceall")
    recs = p.records("airway")
    a, b = recs
    for key in ("analysis", "lineage", "config", "versions", "cli_overrides", "divergent", "overrides", "software"):
        assert a[key] == b[key], key
    assert {w["path"] for w in a["writers"]} == {w["path"] for w in b["writers"]}


def test_derive_follows_parent(example):
    p = example
    p.sm("new", "airway")
    p.commit()
    p.sm("derive", "airway", "kid")
    p.append("config/kid.yaml", "stats: {top_n: 2}\n")
    p.commit()
    out = p.sm("show-config", "kid").stdout
    assert "top_n: 2  # this analysis" in out and "min_length: 1  # defaults" in out
    # a later parent change reaches the live child
    p.append("config/airway.yaml", "count: {min_length: 3}\n")
    p.commit()
    out = p.sm("show-config", "kid").stdout
    assert "min_length: 3  # inherited from airway" in out
    lin = p.read("config/lineage/kid.yaml")
    assert "parent: airway" in lin and "project_commit:" in lin
    p.snakemake("kid")
    lines = p.read("results/kid/results/stats/top_words.tsv").splitlines()
    assert len(lines) == 3  # header + 2


def test_derive_refuses_dirty_parent(example):
    p = example
    p.sm("new", "airway")
    r = p.sm("derive", "airway", "kid", check=False)  # config/airway.yaml not committed yet
    assert r.returncode == 2 and "uncommitted" in r.stderr
    assert not (p.root / "config/kid.yaml").exists() and not (p.root / "results/kid").exists()


def test_names_and_reuse_of_names(example):
    p = example
    assert p.sm("new", "1bad", check=False).returncode == 2
    assert "already used" in p.sm("new", "count", check=False).stderr  # project rule file count.smk
    p.sm("new", "a")
    assert "already used" in p.sm("new", "a", check=False).stderr


def test_wrong_directory_and_version_mismatch(example):
    p = example
    p.sm("new", "a")
    p.commit()
    p.write("results/stray/config.yaml", "")
    (p.root / "results/stray/workflow").symlink_to("../../workflow")
    r = p.snakemake("stray", "-n", check=False)
    assert r.returncode != 0 and "no configuration file" in (r.stdout + r.stderr)
    toml = p.read("snakemolt.toml").replace('version = "0.1', 'version = "9.9')
    p.write("snakemolt.toml", toml)
    r = p.snakemake("a", "-n", check=False)
    assert "Version mismatch" in r.stdout + r.stderr


def test_divergent_run(example, tmp_path):
    p = example
    p.sm("new", "a")
    p.commit()
    extra = tmp_path / "extra.yaml"
    extra.write_text("stats: {top_n: 2}\n")
    p.snakemake("a", "--configfile", str(extra))
    rec = p.records("a")[-1]
    assert rec["divergent"] and rec["cli_overrides"] == {"stats": {"top_n": 2}}
    assert rec["config"]["stats"]["top_n"] == 2
    assert "divergent" in p.sm("tree").stdout


def test_touch_run_marks_outputs_unknown(example):
    p = example
    p.sm("new", "a")
    p.commit()
    p.snakemake("a")
    p.write("data/s1.txt", "something else entirely\n")
    p.snakemake("a", "--touch")
    rec = p.records("a")[-1]
    assert rec["mode"] == "touch"
    assert rec["writers"] and all(w["state"] == "unknown" for w in rec["writers"])


def test_restore_after_a_clone(example, tmp_path):
    import subprocess

    from .conftest import Proj

    p = example
    assert p.sm("restore").stdout.startswith("No analyses yet:")
    p.sm("new", "a")
    p.commit()
    p.sm("derive", "a", "b")
    p.sm("override", "b", "count_words")
    p.commit()
    clone = tmp_path / "clone"
    subprocess.run(["git", "clone", "-q", str(p.root), str(clone)], check=True)
    q = Proj(clone)
    for r in (q.sm("run", "a", "-n", check=False), q.sm("new", "a", check=False)):
        assert r.returncode == 2 and "snakemolt restore a" in r.stderr
    assert q.sm("restore", "a").stdout.startswith("Created results/a/:")
    out = q.sm("restore").stdout
    assert out.startswith("Created results/b/:")
    assert os.readlink(clone / "results/b/modifications.smk") == "../../workflow/rules/b.smk"
    assert "count_words_b" in q.snakemake("b", "-n").stdout
    (clone / "results/a/config.yaml").unlink()
    assert "Added missing links in results/a/ (config.yaml)" in q.sm("restore").stdout
    assert q.sm("restore").stdout.startswith("Every analysis already has")
    assert q.sm("restore", "nope", check=False).returncode == 2
    assert q.sm("check").returncode == 0


@pytest.mark.parametrize("bad_args", [
    ["-d", "results/b"],
    ["--directory", "results/b"],
    ["--directory=results/b"],
    ["--dir=results/b"],
    ["-dresults/b"],
    ["-nd", "results/b"],
    ["-s", "workflow/Snakefile"],
    ["--snakefile=workflow/Snakefile"],
    ["--snake=workflow/Snakefile"],
    ["--sn=workflow/Snakefile"],
    ["--sna", "workflow/Snakefile"],
    ["-ns", "workflow/Snakefile"],
])
def test_run_refuses_directory_and_snakefile_flags(example, bad_args):
    p = example
    p.sm("new", "a")
    p.commit()
    r = p.sm("run", "a", *bad_args, check=False)
    assert r.returncode == 2 and "do not pass" in r.stderr


def test_check_run_args_allows_value_flags_T_and_q_before_d():
    from snakemolt.cli import _check_run_args

    _check_run_args(["-T2", "-q", "all"])
    # -T and -q take arguments in Snakemake, so 'd' in '-Td' / '-qd' is their argument, not -d
    _check_run_args(["-Td", "-qd"])
