import os
from pathlib import Path

from snakemolt.reuse import human, inventory, rebased_target


def test_rebased_target(tmp_path):
    par, kid = tmp_path / "results/par", tmp_path / "results/kid"
    par.mkdir(parents=True)
    rel = Path("a/link")
    # absolute links into the parent move to the child; others stay
    assert rebased_target(rel, str(par / "x/y"), par, kid) == str(kid / "x/y")
    assert rebased_target(rel, "/elsewhere/file", par, kid) == "/elsewhere/file"
    # relative links that stay inside keep working unchanged
    assert rebased_target(rel, "../b/file", par, kid) == "../b/file"
    # relative links that leave the directory keep the same depth, so they are kept
    assert rebased_target(rel, "../../../data/s1.txt", par, kid) == "../../../data/s1.txt"
    # a relative link that names the parent's directory is rebased
    assert rebased_target(rel, "../../par/b/file", par, kid) == "../b/file"


def test_inventory_skips_entry_points_and_snakemake_state(tmp_path):
    wd = tmp_path / "results/par"
    for rel in ["out/a.txt", ".snakemake/metadata/abc", ".snakemake/log/x.log",
                ".snakemake/incomplete/.keep", ".runs/r1.yaml", ".runs/inherited/r0.yaml", ".runs/r1.patch"]:
        (wd / rel).parent.mkdir(parents=True, exist_ok=True)
        (wd / rel).write_text("x")
    os.symlink("../../workflow", wd / "workflow")
    os.symlink("../../config/par.yaml", wd / "config.yaml")
    os.symlink("out/a.txt", wd / "latest")
    inv = inventory(wd)
    assert sorted(map(str, inv.files)) == [".snakemake/metadata/abc", "out/a.txt"]
    assert inv.links == [Path("latest")]
    assert inv.metadata_records == 1
    assert sorted(p.name for p in inv.records) == ["r0.yaml", "r1.patch", "r1.yaml"]


def test_human():
    assert human(999) == "999 B" and human(4600) == "4.6 kB" and human(2.5e9) == "2.5 GB"
