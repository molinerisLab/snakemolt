"""Workspaces: a second, self-contained copy of the project in ``worktrees/<name>/``."""

import json
import os
import shutil
import subprocess
import time

import pytest

from snakemolt import workspaces
from snakemolt.project import Project

from .conftest import WorkflowProject, open_workspace, planned, run_command

pytestmark = pytest.mark.integration
NOTHING_TO_DO = "Nothing to be done"
COUNTS = "results/base/results/count/s1.counts.tsv"


def git_state(project):
    """Everything in Git that a refused command must leave alone."""
    exclude = project.root / ".git/info/exclude"
    return (
        project.git("for-each-ref"),
        project.git("worktree", "list", "--porcelain"),
        project.git("status", "--porcelain", "--ignored"),
        exclude.read_text() if exclude.is_file() else "",
    )


def use_large_ignored_data(project):
    """Inputs above the 1 MB up to which Snakemake records a checksum, outside Git."""
    project.git("rm", "-rq", "--cached", "data")
    project.append(".gitignore", "data/\n")
    for sample in ("s1", "s2", "s3"):
        project.write(f"data/{sample}.txt", f"{sample} the same words again\n" * 50_000)
    project.commit("large inputs")


def put_results_elsewhere(project, folder):
    """``results/`` as a link, for example to a scratch disk."""
    folder.mkdir()
    (project.root / "results").symlink_to(folder)
    project.append(".gitignore", "/results\n")
    defaults = project.read("config/defaults.yaml")  # from there, ../../data leads nowhere
    project.write("config/defaults.yaml", defaults.replace("../../data", str(project.root / "data")))


# --- add -----------------------------------------------------------------------------------


def test_add_with_results(base):
    shown = base.snakemolt("workspace", "add", "trial", "base", "--copy").stdout
    trial = open_workspace(base)
    assert "git worktree add --lock" in shown
    assert trial.git("branch", "--show-current").strip() == "workspace/trial"
    assert base.git("status", "--porcelain") == trial.git("status", "--porcelain") == ""
    assert "\nlocked" in base.git("worktree", "list", "--porcelain")
    assert json.loads(trial.read(".snakemolt/workspace.json"))["name"] == "trial"
    assert trial.read(COUNTS) == base.read(COUNTS)
    assert NOTHING_TO_DO in planned(trial, "base")


def test_add_shares_large_untracked_inputs(base):
    use_large_ignored_data(base)
    base.snakemolt("run", "base", "-c1")
    base.snakemolt("workspace", "add", "trial", "base", "--copy")
    trial = open_workspace(base)
    assert (trial.root / "data").is_symlink() and trial.git("status", "--porcelain") == ""
    assert NOTHING_TO_DO in planned(trial, "base")


def test_add_default_is_copy_on_write(base, reflinks):
    shown = base.snakemolt("workspace", "add", "trial", "base").stdout
    assert "by reflink" in shown
    open_workspace(base).write(COUNTS, "changed\n")
    assert base.read(COUNTS) != "changed\n"


def test_changed_input_leaves_its_results_behind(base):
    base.append("data/s1.txt", "extra\n")
    base.commit("input")
    assert "changed external input" in base.snakemolt("workspace", "add", "trial", "base", "--copy").stdout
    counts = open_workspace(base).root / "results/base/results/count"
    assert sorted(path.name for path in counts.iterdir()) == ["s2.counts.tsv", "s3.counts.tsv"]


def test_add_without_analyses(base):
    base.snakemolt("workspace", "add", "trial")
    trial = open_workspace(base)
    assert not (trial.root / "results").exists()
    assert (trial.root / ".snakemolt/envs").samefile(base.root / ".snakemolt/envs")
    trial.snakemolt("derive", "base", "kid")
    trial.snakemolt("run", "kid", "-c1")
    assert (trial.root / "results/kid" / "results/stats/top_words.tsv").is_file()
    assert not (base.root / "results/kid").exists()


def test_add_when_results_is_a_link(example, tmp_path):
    put_results_elsewhere(example, tmp_path / "scratch")
    example.snakemolt("new", "base")
    example.commit("base")
    example.snakemolt("run", "base", "-c1")
    example.snakemolt("workspace", "add", "trial", "base", "--copy")
    trial = open_workspace(example)
    assert not (trial.root / "results").is_symlink()
    assert NOTHING_TO_DO in planned(trial, "base")


def test_restore_links_inputs_that_appeared_later(base):
    base.append(".gitignore", "*.gz\n")
    base.commit("ignore")
    base.snakemolt("workspace", "add", "trial")
    base.write("data/late.gz", "x")
    trial = open_workspace(base)
    assert "data/late.gz" in trial.snakemolt("restore").stdout
    assert (trial.root / "data/late.gz").samefile(base.root / "data/late.gz")
    assert trial.git("status", "--porcelain") == ""


@pytest.mark.parametrize("removal", ["with Git", "by hand"])
def test_add_continues_an_existing_branch(base, removal):
    base.snakemolt("workspace", "add", "trial")
    trial = open_workspace(base)
    trial.append("workflow/rules/count.smk", "# edited\n")
    trial.snakemolt("save", "-m", "edit")
    if removal == "with Git":
        base.git("worktree", "unlock", "worktrees/trial")
        base.git("worktree", "remove", "--force", "worktrees/trial")
    else:
        shutil.rmtree(trial.root)
    shown = base.snakemolt("workspace", "add", "trial", "base", "--copy").stdout
    assert "continues branch workspace/trial" in shown
    assert "# edited" in trial.read("workflow/rules/count.smk")
    assert trial.git("log", "-1", "--format=%s").strip() == "edit"


def test_add_continues_a_remote_branch(base):
    base.snakemolt("workspace", "add", "trial")
    trial = open_workspace(base)
    trial.append("workflow/rules/count.smk", "# edited\n")
    trial.snakemolt("save", "-m", "edit")
    clone_root = base.root.parent / "clone"
    run_command(["git", "clone", "-q", str(base.root), str(clone_root)], base.root.parent)
    clone = WorkflowProject(clone_root)
    clone.snakemolt("workspace", "add", "trial")
    assert "# edited" in open_workspace(clone).read("workflow/rules/count.smk")
    assert open_workspace(clone).git("branch", "--show-current").strip() == "workspace/trial"


@pytest.mark.parametrize("problem, message", [
    ("unsaved change", "snakemolt save"),
    ("detached HEAD", "not on a branch"),
    ("no such analysis", "does not exist"),
    ("results locked", "holds a lock"),
    ("folder exists", "already exists"),
    ("unfinished workspace", "workspace remove trial"),
    ("invalid name", "Invalid workspace name"),
    ("run in a workspace", "Run this in the main project"),
    ("run in another checkout", "Run this in the main project"),
    ("branch used elsewhere", "checked out in"),
    ("reuse mode without an analysis", "ANALYSIS"),
])
def test_add_refuses_and_creates_nothing(base, problem, message):
    where, arguments = base, ["trial", "base", "--copy"]
    if problem == "unsaved change":
        base.write("notes.txt", "x")
    elif problem == "detached HEAD":
        base.git("checkout", "-q", "--detach")
    elif problem == "no such analysis":
        arguments = ["trial", "nope", "--copy"]
    elif problem == "results locked":
        base.write("results/base/.snakemake/locks/0.input.lock", "x")
    elif problem == "folder exists":
        (base.root / "worktrees/trial").mkdir(parents=True)
    elif problem == "unfinished workspace":
        base.snakemolt("workspace", "add", "trial")
        (base.root / "worktrees/trial/.snakemolt/workspace.json").unlink()
    elif problem == "invalid name":
        arguments = ["a-b"]
    elif problem == "run in a workspace":
        base.snakemolt("workspace", "add", "other")
        where = open_workspace(base, "other")
    elif problem == "run in another checkout":
        base.git("worktree", "add", "-q", "-b", "other", "../other")
        where = WorkflowProject(base.root.parent / "other")
    elif problem == "branch used elsewhere":
        base.git("worktree", "add", "-q", "-b", "workspace/trial", "../other")
    elif problem == "reuse mode without an analysis":
        arguments = ["trial", "--copy"]
    before = git_state(base)
    failure = where.snakemolt("workspace", "add", *arguments, check=False)
    assert failure.returncode == 2 and message in failure.stderr
    assert git_state(base) == before


def test_add_stops_before_creating_anything_without_copy_on_write(base, monkeypatch):
    """The way out is named: the modes that work everywhere."""
    from snakemolt import reuse, workspaces
    from snakemolt.errors import SnakemoltError
    from snakemolt.project import Project

    def no_reflinks(source, target):
        raise OSError("not supported here")

    monkeypatch.setattr(reuse, "clone", no_reflinks)
    before = git_state(base)
    with pytest.raises(SnakemoltError, match="--hardlink.*--copy"):
        workspaces.add(Project(base.root), "trial", ["base"], None, dry_run=False)
    assert git_state(base) == before


def test_dry_run_creates_nothing(base):
    before = git_state(base)
    shown = base.snakemolt("workspace", "add", "trial", "base", "--copy", "--dry-run").stdout
    assert "worktrees/trial" in shown and "results/base" in shown and "git worktree add" not in shown
    assert git_state(base) == before


def test_failed_add_is_undone(base):
    branches = base.git("for-each-ref")
    base.snakemolt("workspace", "add", "trial", "base", "--copy", check=False,
                   extra_env={"SNAKEMOLT_FAULT_AT": "workspace-before-marker"})
    assert not (base.root / "worktrees/trial").exists()
    assert base.git("for-each-ref") == branches
    assert "worktrees/trial" not in base.git("worktree", "list", "--porcelain")
    base.snakemolt("workspace", "add", "trial", "base", "--copy")


def test_failed_add_keeps_a_branch_it_did_not_create(base):
    base.git("branch", "workspace/trial")
    base.snakemolt("workspace", "add", "trial", check=False,
                   extra_env={"SNAKEMOLT_FAULT_AT": "workspace-before-marker"})
    assert not (base.root / "worktrees/trial").exists()
    assert "refs/heads/workspace/trial" in base.git("for-each-ref")


# --- list, tree and check ------------------------------------------------------------------


def edit_and_save(project, message="edit"):
    project.append("workflow/rules/count.smk", f"# {message}\n")
    project.snakemolt("save", "-m", message)


def crash_during_add(project, name):
    project.snakemolt("workspace", "add", name, check=False,
                      extra_env={"SNAKEMOLT_FAULT_AT": "workspace-before-marker", "SNAKEMOLT_FAULT_MODE": "crash"})


def test_list_shows_every_state(base):
    assert "No workspaces" in base.snakemolt("workspace", "list").stdout
    base.snakemolt("workspace", "add", "idea")
    for number in range(3):
        edit_and_save(base, f"main {number}")
    open_workspace(base, "idea").write("notes.txt", "x")
    base.snakemolt("workspace", "add", "trial", "base", "--copy")
    trial = open_workspace(base)
    edit_and_save(trial, "one")
    edit_and_save(trial, "two")
    trial.snakemolt("run", "base", "-c1", "--forceall")
    base.snakemolt("workspace", "add", "new", "base", "--copy")
    base.snakemolt("workspace", "add", "old")
    shutil.rmtree(open_workspace(base, "old").root)
    crash_during_add(base, "half")
    base.git("worktree", "add", "-q", "-b", "mine", "worktrees/mine")  # the user's own, not a workspace
    assert base.snakemolt("workspace", "list").stdout == """\
Workspaces:
  half   worktrees/half   not created completely: 'snakemolt workspace remove half'
  idea   worktrees/idea   unsaved changes; 3 commits behind the main project
  new    worktrees/new    nothing to keep
  old    no folder        'snakemolt workspace add old' brings it back from its branch
  trial  worktrees/trial  2 commits to keep; results to keep: base (last run succeeded)
"""


def test_tree_shows_workspaces_and_names_its_own(base):
    alone = base.snakemolt("tree").stdout
    assert "orkspace" not in alone
    base.snakemolt("workspace", "add", "trial")
    listed = base.snakemolt("workspace", "list").stdout
    assert base.snakemolt("tree").stdout == f"{alone}\n{listed}"
    inside = open_workspace(base).snakemolt("tree").stdout
    assert inside.splitlines()[0] == f"Workspace trial of {base.root.resolve()}" and "Workspaces:" not in inside


def test_check_reports_an_unfinished_workspace(base):
    crash_during_add(base, "trial")
    checked = base.snakemolt("check").stdout
    assert "warning" in checked and "snakemolt workspace remove trial" in checked


@pytest.mark.parametrize("how", ["moved", "copied"])
def test_project_moved_or_copied(base, how, tmp_path):
    base.snakemolt("workspace", "add", "trial", "base", "--copy")
    before = base.git("rev-parse", "workspace/trial")
    if how == "moved":
        base.root.rename(tmp_path / "elsewhere")
    else:
        shutil.copytree(base.root, tmp_path / "elsewhere", symlinks=True)
    project = WorkflowProject(tmp_path / "elsewhere")
    inside = open_workspace(project)
    failure = inside.snakemolt("run", "base", "-c1", check=False)
    assert failure.returncode != 0 and "snakemolt workspace list" in failure.stdout + failure.stderr
    assert "git worktree repair worktrees/trial" in project.snakemolt("workspace", "list").stdout
    assert "repair" not in project.snakemolt("workspace", "list").stdout
    edit_and_save(inside, "in the new place")
    assert project.git("log", "-1", "--format=%s", "workspace/trial").strip() == "in the new place"
    if how == "copied":
        assert base.git("rev-parse", "workspace/trial") == before


def test_copy_of_a_workspace_does_not_take_its_place(base):
    base.snakemolt("workspace", "add", "trial")
    trial = open_workspace(base)
    shutil.copytree(trial.root, base.root / "worktrees/backup", symlinks=True)
    shown = base.snakemolt("workspace", "list").stdout
    assert "repair" not in shown and "backup  worktrees/backup  unknown to Git" in shown
    edit_and_save(trial)  # still connected


def test_old_variant_checkout_is_refused(base):
    """Before workspaces, ``derive --worktree`` made checkouts whose results are in the main project."""
    base.git("worktree", "add", "-q", "-b", "variants/kid", "../proj-variants/kid")
    kid = WorkflowProject(base.root.parent / "proj-variants/kid")
    (kid.root / ".snakemolt").mkdir()
    (kid.root / ".snakemolt/shared-results").symlink_to(base.root / "results")
    failure = kid.snakemolt("new", "other", check=False)
    assert failure.returncode == 2 and "git merge variants/kid" in failure.stderr
    assert "already in the main project's results/" in failure.stderr


# --- keep ----------------------------------------------------------------------------------

SCRIPT = "workflow/modules/stats/workflow/scripts/top_words.py"


@pytest.fixture
def trial(base):
    """A workspace of ``base`` in which the script was changed and the analysis run again."""
    base.snakemolt("workspace", "add", "trial", "base", "--copy")
    workspace = open_workspace(base)
    workspace.append(SCRIPT, "# edited\n")
    workspace.snakemolt("save", "-m", "edit")
    workspace.snakemolt("run", "base", "-c1")
    return workspace


def test_keep_brings_code_and_results(base):
    base.snakemolt("workspace", "add", "trial", "base", "--copy")
    trial = open_workspace(base)
    trial.append(SCRIPT, "# edited\n")
    trial.snakemolt("derive", "base", "fresh")
    trial.snakemolt("save", "-m", "edit")
    trial.snakemolt("run", "fresh", "-c1")
    trial.write("results/fresh/results/figure.pdf", "by hand")
    (trial.root / "results/fresh/results/latest").symlink_to(trial.root / "results/fresh/results/figure.pdf")
    shown = base.snakemolt("workspace", "keep", "trial").stdout
    assert "git merge --ff-only" in shown and "snakemolt workspace remove trial" in shown
    assert base.git("rev-parse", "HEAD") == trial.git("rev-parse", "HEAD")
    assert base.read("results/fresh/results/figure.pdf") == base.read("results/fresh/results/latest") == "by hand"
    assert NOTHING_TO_DO in planned(base, "fresh")
    assert "warning" not in base.snakemolt("check").stdout
    assert not (trial.root / "results/fresh").exists() and (trial.root / "results/base").exists()  # only a copy
    assert "Nothing to keep" in base.snakemolt("workspace", "keep", "trial").stdout


def test_existing_results_need_replace(base, trial):
    base.snakemolt("run", "base", "-c1", "--forceall")
    old_record = base.run_records("base")[-1]["id"]
    before = git_state(base)
    failure = base.snakemolt("workspace", "keep", "trial", check=False)
    assert failure.returncode == 2 and "--replace" in failure.stderr
    assert "results/base (1 run that is only there)" in failure.stderr
    assert git_state(base) == before
    shown = base.snakemolt("workspace", "keep", "trial", "--replace").stdout
    assert (trial.root / f"results/base.replaced/.runs/{old_record}.yaml").is_file()
    assert "results/base.replaced (old results of the main project, 1 run that is only there)" in shown
    assert "# edited" in base.read(SCRIPT)

    trial.snakemolt("restore", "base", "--from", str(base.root), "--copy")
    trial.append(SCRIPT, "# again\n")
    trial.snakemolt("save", "-m", "again")
    trial.snakemolt("run", "base", "-c1")
    base.snakemolt("workspace", "keep", "trial", "--replace")
    assert (trial.root / f"results/base.replaced/.runs/{old_record}.yaml").is_file()
    assert (trial.root / "results/base.replaced2").is_dir()
    assert NOTHING_TO_DO in planned(base, "base")


@pytest.mark.parametrize("problem, message", [
    ("main project has a new commit", "git -C worktrees/trial merge main"),
    ("unsaved change in the workspace", "snakemolt save"),
    ("unsaved change in the main project", "snakemolt save"),
    ("run active in the main project", "holds a lock"),
    ("run active in the workspace", "holds a lock"),
    ("workspace on another branch", "git -C worktrees/trial switch workspace/trial"),
    ("unfinished workspace", "workspace remove trial"),
    ("run in the workspace", "Run this in the main project"),
    ("no such workspace", "No workspace 'nope'. The project has: trial."),
])
def test_keep_refuses_and_changes_nothing(base, trial, problem, message):
    where, name = base, "trial"
    if problem == "main project has a new commit":
        edit_and_save(base)
    elif problem == "unsaved change in the workspace":
        trial.write("notes.txt", "x")
    elif problem == "unsaved change in the main project":
        base.write("notes.txt", "x")
    elif problem == "run active in the main project":
        base.write("results/base/.snakemake/locks/0.input.lock", "x")
    elif problem == "run active in the workspace":
        trial.write("results/base/.snakemake/locks/0.input.lock", "x")
    elif problem == "workspace on another branch":
        trial.git("switch", "-q", "-c", "other")
    elif problem == "unfinished workspace":
        (trial.root / ".snakemolt/workspace.json").unlink()
    elif problem == "run in the workspace":
        where = trial
    elif problem == "no such workspace":
        name = "nope"
    before = git_state(base), trial.read(COUNTS)
    failure = where.snakemolt("workspace", "keep", name, "--replace", check=False)
    assert failure.returncode == 2 and message in failure.stderr
    assert (git_state(base), trial.read(COUNTS)) == before


def test_keep_needs_a_copy_when_results_is_a_link(base, tmp_path):
    shutil.rmtree(base.root / "results")
    put_results_elsewhere(base, tmp_path / "scratch")
    base.commit("results elsewhere")
    base.snakemolt("restore", "base")
    base.snakemolt("run", "base", "-c1")
    (base.root / "results/base.replaced").mkdir()  # from an earlier round
    base.snakemolt("workspace", "add", "trial", "base", "--copy")
    trial = open_workspace(base)
    trial.append(SCRIPT, "# edited\n")
    trial.snakemolt("save", "-m", "edit")
    trial.snakemolt("run", "base", "-c1")
    trial.write("results/base/results/figure.pdf", "by hand")
    before = git_state(base)
    failure = base.snakemolt("workspace", "keep", "trial", check=False)
    assert failure.returncode == 2 and "--replace" in failure.stderr and git_state(base) == before

    shown = base.snakemolt("workspace", "keep", "trial", "--replace").stdout
    assert base.git("rev-parse", "HEAD") == trial.git("rev-parse", "HEAD") and (trial.root / COUNTS).is_file()
    assert "--discard-results" not in shown  # the results are not copied yet
    commands = [line.strip() for line in shown.splitlines() if line.startswith(("  mv", "  snakemolt"))]
    assert commands == [
        "mv results/base results/base.replaced2",
        "snakemolt restore base --from worktrees/trial --copy",
    ]
    subprocess.run(commands[0].split(), cwd=base.root, check=True)
    base.snakemolt(*commands[1].split()[1:])
    assert NOTHING_TO_DO in planned(base, "base")
    assert "nothing to keep" in base.snakemolt("workspace", "list").stdout
    assert "results/figure.pdf" in base.snakemolt("workspace", "keep", "trial").stdout
    assert "results/figure.pdf" in base.snakemolt("workspace", "remove", "trial", check=False).stderr


def test_results_of_a_failed_run_do_not_replace_others(base):
    base.snakemolt("workspace", "add", "trial", "base", "--copy")
    trial = open_workspace(base)
    trial.append(SCRIPT, "raise SystemExit(1)\n")
    trial.snakemolt("save", "-m", "broken")
    trial.snakemolt("run", "base", "-c1", check=False)
    before = git_state(base)
    for options in ([], ["--replace"], ["--replace", "--dry-run"]):
        failure = base.snakemolt("workspace", "keep", "trial", *options, check=False)
        assert failure.returncode == 2 and "last run of base there failed" in failure.stderr
        assert git_state(base) == before and (base.root / "results/base/results/stats/top_words.tsv").is_file()
    (base.root / "results/base").rename(base.root / "results/old")
    assert "may be incomplete" in base.snakemolt("workspace", "keep", "trial").stdout


@pytest.mark.parametrize("made", ["by hand", "by a run without a record"])
def test_results_without_a_run_record_are_named(base, made):
    base.snakemolt("derive", "base", "other")
    base.commit("other")
    base.snakemolt("workspace", "add", "trial", "base", "--copy")
    trial = open_workspace(base)
    if made == "by hand":
        trial.write("results/base/results/figure.pdf", "x")
        name = "results/base (1 file: results/figure.pdf)"
    else:
        trial.snakemolt("restore", "other")
        trial.snakemolt("run", "other", "-c1", "--no-hooks")
        name = "results/other ("
    kept = base.snakemolt("workspace", "keep", "trial").stdout
    assert "Nothing to keep" in kept and name in kept and "by hand" in kept
    refusal = base.snakemolt("workspace", "remove", "trial", check=False).stderr
    assert name in refusal and "by hand" in refusal and "workspace keep" not in refusal


def test_keep_names_large_inputs_that_changed(base):
    """Snakemake compares them by time only, and other analyses must notice the change."""
    base.snakemolt("workspace", "add", "trial", "base", "--copy")
    trial = open_workspace(base)
    trial.write("data/s1.txt", "the same words again\n" * 60_000)
    trial.snakemolt("save", "-m", "larger input")
    trial.snakemolt("run", "base", "-c1")
    for options in (["--dry-run"], []):
        shown = base.snakemolt("workspace", "keep", "trial", "--replace", *options).stdout
        assert "above 1 MB" in shown and "\n  data/s1.txt" in shown


def test_keep_does_not_overwrite_an_ignored_file(base):
    base.append(".gitignore", "notes.txt\n")
    base.commit("ignore")
    base.write("notes.txt", "mine")
    base.snakemolt("workspace", "add", "trial")
    trial = open_workspace(base)
    trial.write("notes.txt", "theirs")
    trial.git("add", "-f", "notes.txt")
    trial.commit("notes")
    before = git_state(base)
    failure = base.snakemolt("workspace", "keep", "trial", check=False)
    assert failure.returncode == 2 and "notes.txt" in failure.stderr
    assert git_state(base) == before and base.read("notes.txt") == "mine"


@pytest.mark.parametrize("changed", ["input", "input under workflow/", "script"])
def test_analyses_that_stay_rerun_after_a_change(base, changed):
    """``other`` runs in the main project after the edit in the workspace, but still with the old files."""
    base.snakemolt("derive", "base", "other")
    edited = {"input": "data/s1.txt", "input under workflow/": "workflow/data/s1.txt", "script": SCRIPT}[changed]
    if changed == "input under workflow/":
        base.git("mv", "data", "workflow/data")
        base.write("config/defaults.yaml", base.read("config/defaults.yaml").replace("../../data", "../../workflow/data"))
    base.commit("other")
    base.snakemolt("workspace", "add", "trial")
    trial = open_workspace(base)
    trial.append(edited, "# new\n")
    trial.snakemolt("save", "-m", "change")
    base.snakemolt("run", "other", "-c1")
    base.snakemolt("workspace", "keep", "trial")
    assert NOTHING_TO_DO not in planned(base, "other")


def test_files_that_the_workspace_got_from_the_main_project_keep_their_time(base):
    base.snakemolt("workspace", "add", "trial")
    trial = open_workspace(base)
    base.append(SCRIPT, "# changed in the main project\n")
    base.commit("script")
    base.snakemolt("run", "base", "-c1")
    trial.git("merge", "-q", "--ff-only", "main")
    trial.append("config/base.yaml", "# note\n")
    trial.snakemolt("save", "-m", "note")
    base.snakemolt("workspace", "keep", "trial")
    assert NOTHING_TO_DO in planned(base, "base")


def test_keep_warns_about_results_older_than_the_code(base, trial):
    trial.append(SCRIPT, "# after the run\n")
    trial.snakemolt("save", "-m", "after the run")
    shown = base.snakemolt("workspace", "keep", "trial", "--replace").stdout
    assert "results/base may be older than the code" in shown and SCRIPT in shown


def test_keep_dry_run_changes_nothing(base, trial):
    before = git_state(base), base.read(COUNTS)
    shown = base.snakemolt("workspace", "keep", "trial", "--replace", "--dry-run").stdout
    assert "results/base" in shown and "1 commit" in shown
    assert (git_state(base), base.read(COUNTS)) == before and (trial.root / COUNTS).is_file()


def test_keep_names_files_that_stay(base):
    base.append(".gitignore", "*.gz\n")
    base.commit("ignore")
    base.write("data/shared.gz", "x")
    base.snakemolt("workspace", "add", "trial")
    trial = open_workspace(base)
    (trial.root / "data/own.gz").write_text("made here")
    edit_and_save(trial)
    shown = base.snakemolt("workspace", "keep", "trial").stdout
    assert "data/own.gz" in shown and "data/shared.gz" not in shown


@pytest.mark.parametrize("point", ["keep-after-merge", "keep-after-set-aside:base", "keep-after-move:base"])
def test_interrupted_keep_can_be_repeated(base, trial, point):
    old, new = (project.run_records("base")[-1]["id"] for project in (base, trial))
    base.snakemolt("workspace", "keep", "trial", "--replace", check=False,
                   extra_env={"SNAKEMOLT_FAULT_AT": point, "SNAKEMOLT_FAULT_MODE": "crash"})
    base.snakemolt("workspace", "keep", "trial", "--replace")
    assert base.git("rev-parse", "HEAD") == trial.git("rev-parse", "HEAD")
    assert base.run_records("base")[-1]["id"] == new
    assert [path.name for path in (trial.root / "results").iterdir()] == ["base.replaced"]
    assert (trial.root / f"results/base.replaced/.runs/{old}.yaml").is_file()
    assert NOTHING_TO_DO in planned(base, "base")


# --- remove --------------------------------------------------------------------------------


def is_gone(project, name="trial"):
    return (
        not (project.root / "worktrees" / name).exists()
        and f"worktrees/{name}" not in project.git("worktree", "list", "--porcelain")
    )


def test_remove_after_keep(base):
    base.append(".gitignore", "*.gz\n")
    base.commit("ignore")
    base.write("data/shared.gz", "x")
    base.snakemolt("workspace", "add", "trial", "base", "--copy")
    trial = open_workspace(base)
    edit_and_save(trial)
    trial.snakemolt("derive", "base", "fresh")
    trial.snakemolt("save", "-m", "fresh")
    trial.snakemolt("run", "fresh", "-c1")
    base.snakemolt("workspace", "keep", "trial")
    shown = base.snakemolt("workspace", "remove", "trial").stdout
    assert "git worktree remove" in shown and "git branch -d workspace/trial" in shown
    assert is_gone(base) and "workspace/trial" not in base.git("for-each-ref")
    assert base.read("data/shared.gz") == "x" and (base.root / ".snakemolt/envs").is_dir()
    assert "No workspaces" in base.snakemolt("workspace", "list").stdout


@pytest.mark.parametrize("only_there, named", [
    ("a run", "results/base"),
    ("a figure made by hand", "results/base"),
    ("a table edited by hand", "results/base"),
    ("results set aside by keep --replace", "results/base.replaced"),
    ("results of a deleted analysis", "results/gone"),
    ("a linked input replaced by a file", "data/own.gz"),
])
def test_remove_refuses_to_lose_work(base, only_there, named):
    base.append(".gitignore", "*.gz\n")
    base.commit("ignore")
    base.write("data/own.gz", "x")
    base.snakemolt("workspace", "add", "trial", "base", "--copy")
    trial = open_workspace(base)
    if only_there == "a run":
        trial.snakemolt("run", "base", "-c1", "--forceall")
    elif only_there == "a figure made by hand":
        trial.write("results/base/results/figure.pdf", "x")
    elif only_there == "a table edited by hand":
        trial.append(COUNTS, "edited\n")
    elif only_there == "results set aside by keep --replace":
        trial.snakemolt("run", "base", "-c1", "--forceall")
        base.snakemolt("workspace", "keep", "trial", "--replace")
    elif only_there == "results of a deleted analysis":
        trial.write("results/gone/table.tsv", "x")
    elif only_there == "a linked input replaced by a file":
        (trial.root / "data/own.gz").unlink()
        trial.write("data/own.gz", "changed")
    before = git_state(base)
    failure = base.snakemolt("workspace", "remove", "trial", check=False)
    assert failure.returncode == 2 and named in failure.stderr and "--discard-results" in failure.stderr
    assert git_state(base) == before and trial.root.is_dir()
    base.snakemolt("workspace", "remove", "trial", "--discard-results")
    assert is_gone(base)


def test_remove_uses_the_clock_of_the_filesystem(base, monkeypatch):
    """On a network disk whose clock is behind, a file edited just after ``add`` seems older than it."""
    main, now = Project(base.root), time.time
    with monkeypatch.context() as patched:
        patched.setattr(time, "time", lambda: now() + 3600)
        workspaces.add(main, "trial", ["base"], "copy", dry_run=False)
    open_workspace(base).append(COUNTS, "edited\n")
    assert "1 file: " in workspaces.results_only_in(workspaces.find(main, "trial"), main).get("base", "")


def test_remove_allows_an_old_copy(base):
    """After a rerun in the main project every older copy differs from it, but holds nothing of its own."""
    base.snakemolt("workspace", "add", "trial", "base", "--copy")
    base.snakemolt("run", "base", "-c1", "--forceall")
    base.append(COUNTS, "edited since\n")
    base.snakemolt("workspace", "remove", "trial")
    assert is_gone(base)


def test_remove_refuses_unsaved_changes(base):
    base.snakemolt("workspace", "add", "trial")
    open_workspace(base).write("notes.txt", "x")
    for arguments in ([], ["--discard-results"]):
        failure = base.snakemolt("workspace", "remove", "trial", *arguments, check=False)
        assert failure.returncode == 2 and "notes.txt" in failure.stderr and "snakemolt save" in failure.stderr
    assert open_workspace(base).read("notes.txt") == "x"


def test_remove_refuses_during_a_run(base):
    base.snakemolt("workspace", "add", "trial", "base", "--copy")
    open_workspace(base).write("results/base/.snakemake/locks/0.input.lock", "x")
    failure = base.snakemolt("workspace", "remove", "trial", "--discard-results", check=False)
    assert failure.returncode == 2 and "holds a lock" in failure.stderr and not is_gone(base)


def test_unmerged_branch_stays(base):
    base.snakemolt("workspace", "add", "trial")
    edit_and_save(open_workspace(base))
    base.git("worktree", "unlock", "worktrees/trial")  # by the user: not a reason to fail
    shown = base.snakemolt("workspace", "remove", "trial").stdout
    assert "workspace/trial" in shown and "1 commit" in shown and "snakemolt workspace add trial" in shown
    assert is_gone(base) and "refs/heads/workspace/trial" in base.git("for-each-ref")


def test_branch_with_an_upstream_goes_too(base):
    base.git("branch", "workspace/trial")
    clone_root = base.root.parent / "clone"
    run_command(["git", "clone", "-q", str(base.root), str(clone_root)], base.root.parent)
    clone = WorkflowProject(clone_root)
    clone.snakemolt("workspace", "add", "trial")
    edit_and_save(open_workspace(clone))
    clone.snakemolt("workspace", "keep", "trial")
    clone.snakemolt("workspace", "remove", "trial")
    assert is_gone(clone) and "refs/heads/workspace/trial" not in clone.git("for-each-ref")


def test_commits_on_another_branch_are_not_lost(base):
    base.snakemolt("workspace", "add", "trial")
    trial = open_workspace(base)
    trial.git("checkout", "-q", "--detach")
    trial.append("workflow/rules/count.smk", "# edited\n")
    trial.commit("on no branch")
    failure = base.snakemolt("workspace", "remove", "trial", "--discard-results", check=False)
    assert failure.returncode == 2 and "not on a branch" in failure.stderr and not is_gone(base)


def test_folder_deleted_by_hand(base):
    base.snakemolt("workspace", "add", "trial")
    shutil.rmtree(open_workspace(base).root)
    base.snakemolt("workspace", "remove", "trial")
    assert is_gone(base) and "workspace/trial" not in base.git("for-each-ref")
    base.snakemolt("workspace", "add", "trial")


def test_unfinished_workspace(base):
    crash_during_add(base, "trial")
    (base.root / "worktrees/trial/config/defaults.yaml").unlink()  # not written yet when it stopped
    base.snakemolt("workspace", "remove", "trial")
    assert is_gone(base) and "workspace/trial" not in base.git("for-each-ref")


def test_unfinished_workspace_without_an_index(base):
    crash_during_add(base, "trial")
    (base.root / ".git/worktrees/trial/index").unlink()
    base.write(".git/worktrees/trial/index.lock", "")
    base.snakemolt("workspace", "remove", "trial")
    assert is_gone(base)


def test_unfinished_workspace_with_a_new_file(base):
    crash_during_add(base, "trial")
    open_workspace(base).write("notes.txt", "x")
    failure = base.snakemolt("workspace", "remove", "trial", check=False)
    assert failure.returncode == 2 and "notes.txt" in failure.stderr and not is_gone(base)


def test_write_protected_outputs(base):
    base.snakemolt("workspace", "add", "trial", "base", "--copy")
    protected = open_workspace(base).root / "results/base/results/protected"
    protected.mkdir()
    (protected / "table.tsv").write_text("x")
    (protected / "table.tsv").chmod(0o444)
    protected.chmod(0o555)
    base.snakemolt("workspace", "remove", "trial", "--discard-results")
    assert is_gone(base)
