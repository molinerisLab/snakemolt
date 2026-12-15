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


def test_same_second_order_and_subsecond_rewrite(tmp_path):
    d = tmp_path / ".runs"
    d.mkdir()
    for suffix, epoch in [("fff", 1.1), ("aaa", 1.2)]:
        (d / f"19700101T000001Z_{suffix}.yaml").write_text(f"start_epoch: {epoch}\n")
    assert [runs.load_record(f)["start_epoch"] for f in runs.list_records(tmp_path)] == [1.1, 1.2]

    output = tmp_path / "out"
    output.write_text("unchanged")
    write_meta(tmp_path, "out", 1.1)
    writer, = runs.writers_since(tmp_path, 1)
    meta = dict(runs.metadata_records(tmp_path))["out"]
    assert runs.writer_problem(output, writer, meta) is None
    meta["starttime"] = 1.2
    assert "later write" in runs.writer_problem(output, writer, meta)


def test_latest_writers_downgrades_legacy_interrupted_recorded_writers(tmp_path):
    for subdir, name in ((".runs", "20260101T000001Z_aaa.yaml"), (".runs/inherited", "20260101T000000Z_bbb.yaml")):
        d = tmp_path / subdir
        d.mkdir(parents=True, exist_ok=True)
        path_name = "own.txt" if subdir == ".runs" else "inh.txt"
        (d / name).write_text(
            f"outcome: interrupted\nwriters:\n  - path: {path_name}\n    state: recorded\n"
        )
    got = {w["path"]: (w["state"], inh) for _p, _r, w, inh in runs.latest_writers(tmp_path)}
    assert got == {"own.txt": ("unconfirmed", False), "inh.txt": ("unconfirmed", True)}


def test_run_recorder_survives_external_untracked_links_error(tmp_path, monkeypatch):
    from types import SimpleNamespace

    from snakemolt import gitutil
    from snakemolt.errors import SnakemoltError
    from snakemolt.project import Project

    root = tmp_path / "proj"
    (root / "config").mkdir(parents=True)
    (root / "config/a.yaml").write_text("# a\n")
    wd = root / "results/a"
    wd.mkdir(parents=True)
    ctx = SimpleNamespace(
        project=Project(root),
        name="a",
        config={},
        versions={"installed": {"snakemake": "9.27.2"}, "checked": True},
        input_manifest=None,
        resolved=SimpleNamespace(frozen=False, parent=None, frozen_from=None, chain=["a"],
                                 base=None, cli={}, divergent=False),
        override_plan=SimpleNamespace(files=[], versions={}, new_rules=[]),
        workflow=SimpleNamespace(workdir_init=str(wd), touch=False, execution_settings=None,
                                 rerun_triggers=[]),
    )
    monkeypatch.chdir(wd)
    monkeypatch.setattr(gitutil, "is_repo", lambda _r: True)
    monkeypatch.setattr(gitutil, "submodules", lambda _r: [])
    monkeypatch.setattr(gitutil, "ignored_entries", lambda *_a, **_kw: [])
    monkeypatch.setattr(gitutil, "outside_links", lambda *_a, **_kw: [])
    monkeypatch.setattr(gitutil, "project_prefix", lambda _r: None)
    monkeypatch.setattr(gitutil, "head", lambda _r: "deadbeef")
    monkeypatch.setattr(gitutil, "is_dirty", lambda _r: False)
    monkeypatch.setattr(gitutil, "external_untracked_links",
                        lambda *_a, **_kw: (_ for _ in ()).throw(SnakemoltError("boom")))
    rec = runs.RunRecorder(ctx)
    rec._onstart(None)
    assert rec.path is not None and rec.path.parent == wd / ".runs" and rec.path.is_file()


def test_save_patch_reports_toplevel_path_for_nested_project_untracked_repo(tmp_path, capsys):
    import subprocess

    outer = tmp_path / "outer"
    demo = outer / "demo"
    sub = outer / "untracked_sub"
    for d in (outer, sub):
        d.mkdir(parents=True)
        subprocess.run(["git", "-C", str(d), "init", "-q"], check=True)
        subprocess.run(["git", "-C", str(d), "config", "user.email", "t@t"], check=True)
        subprocess.run(["git", "-C", str(d), "config", "user.name", "t"], check=True)
        (d / "a.txt").write_text("a\n")
        subprocess.run(["git", "-C", str(d), "add", "-A"], check=True)
        subprocess.run(["git", "-C", str(d), "commit", "-qm", "init"], check=True)
    demo.mkdir()
    info = {"dirty": True}
    runs.RunRecorder._save_patch(demo, info, tmp_path / "r.patch", extra=[sub])
    err = capsys.readouterr().err
    assert f"{outer.resolve()}/untracked_sub" in err and "demo/untracked_sub" not in err
