import subprocess

from snakemolt import gitutil


def git(cwd, *args):
    subprocess.run(["git", "-c", "user.name=t", "-c", "user.email=t@t", *args], cwd=cwd, check=True,
                   capture_output=True)


def repo(path):
    path.mkdir(parents=True, exist_ok=True)
    git(path, "init", "-q")
    (path / "a.txt").write_text("a\n")
    git(path, "add", "-A")
    git(path, "commit", "-qm", "init")
    return path


def test_patch_lists_an_untracked_repository_without_reading_it(tmp_path):
    root = repo(tmp_path / "p")
    repo(root / "nested")
    (root / "new.txt").write_text("new\n")
    patch = gitutil.patch(root)
    assert {"path": "nested/", "repository": True} in patch["untracked"]
    assert b"new.txt" in patch["data"] and not patch["truncated"]


def test_patch_does_not_encode_a_file_over_the_cap(tmp_path):
    root = repo(tmp_path / "p")
    (root / "big.bin").write_bytes(b"\0" * 4096)
    patch = gitutil.patch(root, cap=1000)
    assert patch["truncated"] and patch["data"] is None
    assert patch["untracked"][0]["size"] == 4096


def test_blob_id_in_a_project_below_the_repository_root(tmp_path):
    outer = repo(tmp_path / "outer")
    (outer / "proj").mkdir()
    (outer / "proj/x.yaml").write_text("x: 1\n")
    git(outer, "add", "-A")
    git(outer, "commit", "-qm", "proj")
    assert gitutil.blob_id(outer / "proj", outer / "proj/x.yaml") is not None
