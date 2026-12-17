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


def test_dependent_outputs_ignores_dot_ancestor(tmp_path):
    from snakemolt.reuse import _dependent_outputs

    (tmp_path / "out.txt").write_text("ok\n")
    entries = [(tmp_path / "m", "out.txt", {"input": ["."]})]
    assert _dependent_outputs(tmp_path, entries, {"out.txt"}, {"notes.txt"}) == set()


def _record_output(wd: Path, rel: str, *, job: str, rule: str, inputs=(), logs=(), stale: bool = False):
    import base64
    import json

    from snakemolt import reuse, runs

    target = wd / rel
    if not target.exists():
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(f"{rel}\n")
    for lg in logs:
        lp = wd / lg
        lp.parent.mkdir(parents=True, exist_ok=True)
        if not lp.exists():
            lp.write_text(f"log {lg}\n")
    ts = target / ".snakemake_timestamp"
    st_mtime = os.stat(ts if target.is_dir() and ts.exists() else target, follow_symlinks=False).st_mtime
    rec = {
        "rule": rule,
        "input": list(inputs),
        "log": list(logs),
        "incomplete": False,
        "record_format_version": reuse._record_format() or 6,
        "starttime": st_mtime - 0.1,
        "endtime": st_mtime - 10.0 if stale else st_mtime,
    }
    mdir = wd / ".snakemake/metadata"
    mdir.mkdir(parents=True, exist_ok=True)
    (mdir / base64.urlsafe_b64encode(rel.encode()).decode()).write_text(json.dumps(rec))
    return {
        "path": rel,
        "rule": rule,
        "job": job,
        "state": "recorded",
        "metadata_sha256": runs.metadata_digest(rec),
        "output_stamp": runs.output_stamp(target),
    }


def test_checkable_drops_dependent_outputs_of_sibling_dropped_log_and_keeps_empty_subdirs(tmp_path):
    from snakemolt import reuse, yamlio

    wd = tmp_path / "results/par"
    wd.mkdir(parents=True)
    writers = [
        _record_output(wd, "results/a.txt", job="j1", rule="r1", logs=["logs/j1.log"]),
        _record_output(wd, "results/b.txt", job="j1", rule="r1", logs=["logs/j1.log"], stale=True),
        _record_output(wd, "results/qc.txt", job="j2", rule="r2", inputs=["logs/j1.log"], logs=["logs/j2.log"]),
        _record_output(wd, "results/qc3.txt", job="j3", rule="r3", inputs=["logs/j2.log"]),
    ]
    # A valid directory() output containing an empty subdirectory
    pdir = wd / "out/pdir"
    (pdir / "empty_sub").mkdir(parents=True)
    (pdir / "data.txt").write_text("ok\n")
    (pdir / ".snakemake_timestamp").write_text("")
    writers.append(_record_output(wd, "out/pdir", job="j4", rule="r4"))

    rdir = wd / ".runs"
    rdir.mkdir()
    (rdir / "20260101T000001Z_aaa.yaml").write_text(yamlio.dumps({
        "outcome": "succeeded",
        "start_epoch": 1.0,
        "writers": writers,
    }))
    inv = reuse.inventory(wd)
    kept, left = reuse.checkable(wd, inv)
    assert Path("results/qc.txt") not in kept.files
    assert Path("results/qc3.txt") not in kept.files
    assert Path("results/qc.txt") in left.get("downstream", [])
    assert Path("results/qc3.txt") in left.get("downstream", [])
    assert Path("out/pdir/empty_sub") in kept.dirs
