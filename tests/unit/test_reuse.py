import os
from pathlib import Path

from snakemolt.reuse import human, inventory, rebased_target


def test_rebased_target(tmp_path):
    parent_workdir, child_workdir = tmp_path / "results/par", tmp_path / "results/kid"
    parent_workdir.mkdir(parents=True)
    relative_path = Path("a/link")
    # absolute links into the parent move to the child; others stay
    assert rebased_target(relative_path, str(parent_workdir / "x/y"), parent_workdir, child_workdir) == str(
        child_workdir / "x/y"
    )
    assert rebased_target(relative_path, "/elsewhere/file", parent_workdir, child_workdir) == "/elsewhere/file"
    # relative links that stay inside keep working unchanged
    assert rebased_target(relative_path, "../b/file", parent_workdir, child_workdir) == "../b/file"
    # relative links that leave the directory keep the same depth, so they are kept
    assert (
        rebased_target(relative_path, "../../../data/s1.txt", parent_workdir, child_workdir)
        == "../../../data/s1.txt"
    )
    # a relative link that names the parent's directory is rebased
    assert rebased_target(relative_path, "../../par/b/file", parent_workdir, child_workdir) == "../b/file"


def test_inventory_skips_entry_points_and_snakemake_state(tmp_path):
    workdir = tmp_path / "results/par"
    for relative_path in [
        "out/a.txt",
        ".snakemake/metadata/abc",
        ".snakemake/log/x.log",
        ".snakemake/incomplete/.keep",
        ".runs/r1.yaml",
        ".runs/inherited/r0.yaml",
        ".runs/r1.patch",
    ]:
        (workdir / relative_path).parent.mkdir(parents=True, exist_ok=True)
        (workdir / relative_path).write_text("x")
    os.symlink("../../workflow", workdir / "workflow")
    os.symlink("../../config/par.yaml", workdir / "config.yaml")
    os.symlink("out/a.txt", workdir / "latest")
    result_inventory = inventory(workdir)
    assert sorted(map(str, result_inventory.files)) == [".snakemake/metadata/abc", "out/a.txt"]
    assert result_inventory.links == [Path("latest")]
    assert result_inventory.metadata_records == 1
    assert sorted(record_path.name for record_path in result_inventory.records) == [
        "r0.yaml",
        "r1.patch",
        "r1.yaml",
    ]


def test_human():
    assert human(999) == "999 B" and human(4600) == "4.6 kB" and human(2.5e9) == "2.5 GB"


def test_downstream_ignores_dot_ancestor(tmp_path):
    from snakemolt.reuse import _dependent_outputs

    (tmp_path / "out.txt").write_text("ok\n")
    entries = [(tmp_path / "m", "out.txt", {"input": ["."]})]
    assert _dependent_outputs(tmp_path, entries, {"out.txt"}, {"notes.txt"}) == set()


def write_output_metadata(
    workdir: Path, relative_path: str, *, job: str, rule: str, inputs=(), logs=(), stale: bool = False
):
    import base64
    import json

    from snakemolt import reuse, runs

    target = workdir / relative_path
    if not target.exists():
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(f"{relative_path}\n")
    for log_name in logs:
        log_path = workdir / log_name
        log_path.parent.mkdir(parents=True, exist_ok=True)
        if not log_path.exists():
            log_path.write_text(f"log {log_name}\n")
    timestamp_path = target / ".snakemake_timestamp"
    st_mtime = os.stat(
        timestamp_path if target.is_dir() and timestamp_path.exists() else target, follow_symlinks=False
    ).st_mtime
    metadata = {
        "rule": rule,
        "input": list(inputs),
        "log": list(logs),
        "incomplete": False,
        "record_format_version": reuse._record_format() or 6,
        "starttime": st_mtime - 0.1,
        "endtime": st_mtime - 10.0 if stale else st_mtime,
    }
    metadata_dir = workdir / ".snakemake/metadata"
    metadata_dir.mkdir(parents=True, exist_ok=True)
    (metadata_dir / base64.urlsafe_b64encode(relative_path.encode()).decode()).write_text(json.dumps(metadata))
    return {
        "path": relative_path,
        "rule": rule,
        "job": job,
        "state": "recorded",
        "metadata_sha256": runs.metadata_digest(metadata),
        "output_stamp": runs.output_stamp(target),
    }


def test_checkable_drops_downstream_of_sibling_dropped_log_and_keeps_empty_subdirs(tmp_path):
    from snakemolt import reuse, yamlio

    workdir = tmp_path / "results/par"
    workdir.mkdir(parents=True)
    writers = [
        write_output_metadata(workdir, "results/a.txt", job="j1", rule="r1", logs=["logs/j1.log"]),
        write_output_metadata(
            workdir, "results/b.txt", job="j1", rule="r1", logs=["logs/j1.log"], stale=True
        ),
        write_output_metadata(
            workdir, "results/qc.txt", job="j2", rule="r2", inputs=["logs/j1.log"], logs=["logs/j2.log"]
        ),
        write_output_metadata(workdir, "results/qc3.txt", job="j3", rule="r3", inputs=["logs/j2.log"]),
    ]
    # A valid directory() output containing an empty subdirectory
    directory_output = workdir / "out/pdir"
    (directory_output / "empty_sub").mkdir(parents=True)
    (directory_output / "data.txt").write_text("ok\n")
    (directory_output / ".snakemake_timestamp").write_text("")
    writers.append(write_output_metadata(workdir, "out/pdir", job="j4", rule="r4"))

    records_dir = workdir / ".runs"
    records_dir.mkdir()
    (records_dir / "20260101T000001Z_aaa.yaml").write_text(
        yamlio.dumps(
            {
                "outcome": "succeeded",
                "start_epoch": 1.0,
                "writers": writers,
            }
        )
    )
    result_inventory = reuse.inventory(workdir)
    reusable, excluded_by_reason = reuse.checkable(workdir, result_inventory)
    assert Path("results/qc.txt") not in reusable.files
    assert Path("results/qc3.txt") not in reusable.files
    assert Path("results/qc.txt") in excluded_by_reason.get("downstream", [])
    assert Path("results/qc3.txt") in excluded_by_reason.get("downstream", [])
    assert Path("out/pdir/empty_sub") in reusable.dirs


def test_cross_checkout_drops_external_links_and_their_consumers(tmp_path):
    from snakemolt import reuse, yamlio

    workdir = tmp_path / "source/results/base"
    workdir.mkdir(parents=True)
    (tmp_path / "outside").write_text("baseline")
    (workdir / "link").symlink_to(tmp_path / "outside")
    writers = [
        write_output_metadata(workdir, "link", job="j1", rule="r1"),
        write_output_metadata(workdir, "final", job="j2", rule="r2", inputs=["link"]),
    ]
    (workdir / ".runs").mkdir()
    (workdir / ".runs/r.yaml").write_text(yamlio.dumps({"outcome": "succeeded", "writers": writers}))
    result_inventory = reuse.inventory(workdir)
    reusable, excluded_by_reason = reuse.checkable(workdir, result_inventory, tmp_path / "other/results/base")
    assert not reusable.links and not reusable.files
    assert excluded_by_reason[reuse.INPUT_UNKNOWN] == [Path("link")]
    assert excluded_by_reason[reuse.DOWNSTREAM] == [Path("final")]
