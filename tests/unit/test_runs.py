import base64
import json

from snakemolt import runs


def write_job_metadata(workdir, path, starttime):
    metadata_dir = workdir / ".snakemake" / "metadata"
    metadata_dir.mkdir(parents=True, exist_ok=True)
    encoded_path = base64.urlsafe_b64encode(path.encode()).decode()
    (metadata_dir / encoded_path).write_text(
        json.dumps({"rule": "r", "starttime": starttime, "endtime": starttime + 0.1, "incomplete": False})
    )


def test_writers_exclude_jobs_started_before_the_run(tmp_path):
    # Snakemake's starttime is the mtime of a marker in .snakemake/: compare it with the
    # filesystem's clock at the run's start, with no tolerance that would reach into the
    # previous run (or into metadata copied from the parent by --reuse-results).
    start = runs.fs_now(tmp_path)
    write_job_metadata(tmp_path, "previous_run.txt", start - 0.5)
    write_job_metadata(tmp_path, "this_run.txt", start + 0.01)
    assert [writer["path"] for writer in runs.writers_since(tmp_path, start)] == ["this_run.txt"]


def test_fs_now_leaves_nothing_behind(tmp_path):
    runs.fs_now(tmp_path)
    assert list((tmp_path / ".snakemake").iterdir()) == []


def test_same_second_order_and_subsecond_rewrite(tmp_path):
    records_dir = tmp_path / ".runs"
    records_dir.mkdir()
    for suffix, epoch in [("fff", 1.1), ("aaa", 1.2)]:
        (records_dir / f"19700101T000001Z_{suffix}.yaml").write_text(f"start_epoch: {epoch}\n")
    assert [runs.load_record(record_path)["start_epoch"] for record_path in runs.list_records(tmp_path)] == [
        1.1,
        1.2,
    ]

    output = tmp_path / "out"
    output.write_text("unchanged")
    write_job_metadata(tmp_path, "out", 1.1)
    writer, = runs.writers_since(tmp_path, 1)
    metadata = dict(runs.metadata_records(tmp_path))["out"]
    assert runs.writer_problem(output, writer, metadata) is None
    metadata["starttime"] = 1.2
    assert "later write" in runs.writer_problem(output, writer, metadata)


def test_latest_writers_downgrades_legacy_interrupted_recorded_writers(tmp_path):
    for subdir, name in ((".runs", "20260101T000001Z_aaa.yaml"), (".runs/inherited", "20260101T000000Z_bbb.yaml")):
        records_dir = tmp_path / subdir
        records_dir.mkdir(parents=True, exist_ok=True)
        path_name = "own.txt" if subdir == ".runs" else "inh.txt"
        (records_dir / name).write_text(
            f"outcome: interrupted\nwriters:\n  - path: {path_name}\n    state: recorded\n"
        )
    writer_states = {
        writer["path"]: (writer["state"], inherited)
        for _p, _r, writer, inherited in runs.latest_writers(tmp_path)
    }
    assert writer_states == {"own.txt": ("unconfirmed", False), "inh.txt": ("unconfirmed", True)}


def test_run_recorder_survives_external_untracked_links_error(tmp_path, monkeypatch):
    from types import SimpleNamespace

    from snakemolt import gitutil
    from snakemolt.errors import SnakemoltError
    from snakemolt.project import Project

    root = tmp_path / "proj"
    (root / "config").mkdir(parents=True)
    (root / "config/a.yaml").write_text("# a\n")
    workdir = root / "results/a"
    workdir.mkdir(parents=True)
    workflow_context = SimpleNamespace(
        project=Project(root),
        name="a",
        config={},
        versions={"installed": {"snakemake": "9.27.2"}, "checked": True},
        input_manifest=None,
        resolved=SimpleNamespace(
            frozen=False, parent=None, frozen_from=None, chain=["a"], base=None, cli={}, divergent=False
        ),
        override_plan=SimpleNamespace(files=[], versions={}, new_rules=[]),
        workflow=SimpleNamespace(
            workdir_init=str(workdir), touch=False, execution_settings=None, rerun_triggers=[]
        ),
    )
    monkeypatch.chdir(workdir)
    monkeypatch.setattr(gitutil, "is_repo", lambda _r: True)
    monkeypatch.setattr(gitutil, "submodules", lambda _r: [])
    monkeypatch.setattr(gitutil, "ignored_entries", lambda *_a, **_kw: [])
    monkeypatch.setattr(gitutil, "outside_links", lambda *_a, **_kw: [])
    monkeypatch.setattr(gitutil, "project_prefix", lambda _r: None)
    monkeypatch.setattr(gitutil, "head", lambda _r: "deadbeef")
    monkeypatch.setattr(gitutil, "is_dirty", lambda _r: False)
    monkeypatch.setattr(gitutil, "external_untracked_links",
                        lambda *_a, **_kw: (_ for _ in ()).throw(SnakemoltError("boom")))
    recorder = runs.RunRecorder(workflow_context)
    recorder._onstart(None)
    assert recorder.path is not None and recorder.path.parent == workdir / ".runs" and recorder.path.is_file()


def test_save_patch_reports_toplevel_path_for_nested_project_untracked_repo(tmp_path, capsys):
    import subprocess

    outer = tmp_path / "outer"
    demo = outer / "demo"
    nested_repo = outer / "untracked_sub"
    for repo_dir in (outer, nested_repo):
        repo_dir.mkdir(parents=True)
        subprocess.run(["git", "-C", str(repo_dir), "init", "-q"], check=True)
        subprocess.run(["git", "-C", str(repo_dir), "config", "user.email", "t@t"], check=True)
        subprocess.run(["git", "-C", str(repo_dir), "config", "user.name", "t"], check=True)
        (repo_dir / "a.txt").write_text("a\n")
        subprocess.run(["git", "-C", str(repo_dir), "add", "-A"], check=True)
        subprocess.run(["git", "-C", str(repo_dir), "commit", "-qm", "init"], check=True)
    demo.mkdir()
    info = {"dirty": True}
    runs.RunRecorder._save_patch(demo, info, tmp_path / "r.patch", extra=[nested_repo])
    stderr = capsys.readouterr().err
    assert f"{outer.resolve()}/untracked_sub" in stderr and "demo/untracked_sub" not in stderr
