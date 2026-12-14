import base64
import json

from snakemolt import runs


def write_meta(workdir, path, starttime):
    d = workdir / ".snakemake" / "metadata"
    d.mkdir(parents=True, exist_ok=True)
    name = base64.urlsafe_b64encode(path.encode()).decode()
    (d / name).write_text(json.dumps({"rule": "r", "starttime": starttime, "endtime": starttime + 0.1,
                                      "incomplete": False}))


def test_writers_exclude_jobs_started_before_the_run(tmp_path):
    # Snakemake's starttime is the mtime of a marker in .snakemake/: compare it with the
    # filesystem's clock at the run's start, with no tolerance that would reach into the
    # previous run (or into metadata copied from the parent by --reuse-results).
    start = runs.fs_now(tmp_path)
    write_meta(tmp_path, "previous_run.txt", start - 0.5)
    write_meta(tmp_path, "this_run.txt", start + 0.01)
    assert [w["path"] for w in runs.writers_since(tmp_path, start)] == ["this_run.txt"]


def test_fs_now_leaves_nothing_behind(tmp_path):
    runs.fs_now(tmp_path)
    assert list((tmp_path / ".snakemake").iterdir()) == []
