"""Links from a workspace to the inputs that the main project's Git ignores."""

import os
import subprocess

import pytest

from snakemolt import gitutil
from snakemolt.errors import SnakemoltError
from snakemolt.input_links import link_inputs, linked_paths, main_project
from snakemolt.project import Project


def run_git(cwd, *args):
    subprocess.run(["git", "-c", "user.name=t", "-c", "user.email=t@t", *args], cwd=cwd, check=True,
                   capture_output=True)


def write(root, path, text="x\n"):
    (root / path).parent.mkdir(parents=True, exist_ok=True)
    (root / path).write_text(text)
    os.utime(root / path, (1_000_000_000, 1_000_000_000))


@pytest.fixture
def make_checkouts(tmp_path):
    """``make_checkouts(ignore, ignored, tracked)``: a project and its workspace, as ``(main, workspace)``."""

    def _make(ignore="data/", ignored=("data/a",), tracked=(), settings=""):
        root = tmp_path / "proj"
        write(root, "snakemolt.toml", settings)
        write(root, ".gitignore", f"{ignore}\n")
        for path in (*ignored, *tracked):
            write(root, path)
        run_git(root, "init", "-q")
        run_git(root, "add", "-f", ".gitignore", "snakemolt.toml", *tracked)
        run_git(root, "commit", "-qm", "init")
        run_git(root, "worktree", "add", "-q", "-b", "workspace/trial", "worktrees/trial")
        gitutil.exclude(root, "/worktrees/")
        return Project(root), Project(root / "worktrees/trial")

    return _make


@pytest.mark.parametrize("ignore, ignored, tracked, links", [
    ("data/", ["data/x/a"], ["w"], ["data"]),
    ("*.fq", ["data/s1/a.fq"], ["data/t"], ["data/s1/a.fq"]),
    ("data/", ["data/x/a", "data/y/b"], ["data/x/keep"], ["data/x/a", "data/y"]),
    ("*.fq", ["data/run [1]/è b.fq"], ["data/run [1]/t"], ["data/run [1]/è b.fq"]),
    ("data/run [[]1]/", ["data/run [1]/b"], ["data/t"], ["data/run [1]"]),
])
def test_links_what_the_main_project_ignores(make_checkouts, ignore, ignored, tracked, links):
    main, workspace = make_checkouts(ignore, ignored, tracked)
    assert link_inputs(main, workspace) == links
    for link in links:
        assert not os.path.isabs(os.readlink(workspace.root / link))
        assert (workspace.root / link).resolve() == (main.root / link).resolve()
        assert os.lstat(workspace.root / link).st_mtime_ns == os.lstat(main.root / link).st_mtime_ns
    assert gitutil.changes(workspace.root) == gitutil.changes(main.root) == []
    assert link_inputs(main, workspace) == []


def test_data_that_is_itself_a_link(make_checkouts, tmp_path):
    main, workspace = make_checkouts("/data", ignored=())
    write(tmp_path / "scratch", "a")
    (main.root / "data").symlink_to(tmp_path / "scratch")
    assert link_inputs(main, workspace) == ["data"]
    assert (workspace.root / "data/a").read_text() == "x\n"


def test_file_of_the_workspace_is_kept(make_checkouts):
    main, workspace = make_checkouts("*.fq", ["data/a.fq", "data/b.fq"], ["data/t"])
    write(workspace.root, "data/a.fq", "own version\n")
    assert link_inputs(main, workspace) == ["data/b.fq"]
    assert (workspace.root / "data/a.fq").read_text() == "own version\n"


def test_nothing_is_created_through_a_link_of_the_user(make_checkouts, tmp_path):
    main, workspace = make_checkouts("*.fq", ["data/a.fq"])
    (tmp_path / "own").mkdir()
    (workspace.root / "data").symlink_to(tmp_path / "own")
    assert link_inputs(main, workspace) == []
    assert not any((tmp_path / "own").iterdir())


def test_new_file_beside_a_link_stays_visible_in_main(make_checkouts):
    main, workspace = make_checkouts("*.fq", ["data/s1/a.fq"], ["data/t"])
    link_inputs(main, workspace)
    write(main.root, "data/s1/notes.txt")
    assert gitutil.changes(main.root) == [("??", "data/s1/notes.txt")]


def test_other_paths_come_from_the_settings(make_checkouts):
    main, workspace = make_checkouts("references/", ["references/genome.fa"], ["w"],
                                     '[workspace]\nlink = ["references", "absent"]\n')
    assert link_inputs(main, workspace) == ["references"]
    assert linked_paths(main) == ["references", "absent"]


@pytest.mark.parametrize("value", ['["/abs"]', '["../out"]', '["."]', '["results"]', '["worktrees/x"]', '[".git"]',
                                   '[".snakemolt"]', '[""]', '["a", 1]', '"data"'])
def test_invalid_setting_is_refused(make_project, value):
    project = make_project({"snakemolt.toml": f"[workspace]\nlink = {value}\n"})
    with pytest.raises(SnakemoltError, match=r"\[workspace\] link"):
        linked_paths(project)


def test_main_project_of_a_workspace_only(make_checkouts, tmp_path):
    main, workspace = make_checkouts()
    run_git(main.root, "worktree", "add", "-q", "-b", "other", "../other")
    assert main_project(workspace).root.samefile(main.root)
    assert main_project(main) is None
    assert main_project(Project(tmp_path / "other")) is None
