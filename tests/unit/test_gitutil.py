import shutil
import subprocess

import pytest

from snakemolt import gitutil
from snakemolt.errors import SnakemoltError


def run_git(cwd, *args):
    subprocess.run(["git", "-c", "user.name=t", "-c", "user.email=t@t", *args], cwd=cwd, check=True,
                   capture_output=True)


def create_repository(path):
    path.mkdir(parents=True, exist_ok=True)
    run_git(path, "init", "-q")
    (path / "a.txt").write_text("a\n")
    run_git(path, "add", "-A")
    run_git(path, "commit", "-qm", "init")
    return path


def test_patch_lists_an_untracked_repository_without_reading_it(tmp_path):
    root = create_repository(tmp_path / "p")
    create_repository(root / "nested")
    (root / "new.txt").write_text("new\n")
    patch = gitutil.patch(root)
    assert {"path": "nested/", "repository": True} in patch["untracked"]
    assert b"new.txt" in patch["data"] and not patch["truncated"]


def test_patch_does_not_encode_a_file_over_the_cap(tmp_path):
    root = create_repository(tmp_path / "p")
    (root / "big.bin").write_bytes(b"\0" * 4096)
    patch = gitutil.patch(root, max_bytes=1000)
    assert patch["truncated"] and patch["data"] is None
    assert patch["untracked"][0]["size"] == 4096


def test_blob_id_in_a_project_below_the_repository_root(tmp_path):
    outer = create_repository(tmp_path / "outer")
    (outer / "proj").mkdir()
    (outer / "proj/x.yaml").write_text("x: 1\n")
    run_git(outer, "add", "-A")
    run_git(outer, "commit", "-qm", "proj")
    assert gitutil.blob_id(outer / "proj", outer / "proj/x.yaml") is not None


def test_submodule_paths_lists_submodules_of_the_whole_repository(tmp_path):
    module_repo = create_repository(tmp_path / "mod")
    outer = create_repository(tmp_path / "outer")
    project = outer / "proj"
    project.mkdir()
    assert gitutil.submodule_paths(project) == []
    run_git(outer, "-c", "protocol.file.allow=always", "submodule", "add", "-q", str(module_repo), "shared/my mod")
    assert gitutil.submodule_paths(project) == ["shared/my mod"]
    # 'git add' records a cloned folder as a submodule too, without a .gitmodules entry
    create_repository(project / "cloned")
    run_git(outer, "add", "proj")
    assert gitutil.submodule_paths(project) == ["proj/cloned", "shared/my mod"]
    assert gitutil.submodule_paths(tmp_path) == []


def test_nested_project_patch_uses_repo_relative_paths(tmp_path):
    outer = create_repository(tmp_path / "outer")
    demo = outer / "demo"
    (demo / "workflow/rules").mkdir(parents=True)
    (demo / "tracked.txt").write_text("v1\n")
    run_git(outer, "add", "-A")
    run_git(outer, "commit", "-qm", "demo")
    (outer / ".git/info/exclude").write_text("demo/workflow/rules/base.smk\n")
    (demo / "tracked.txt").write_text("v2\n")
    (demo / "untracked.txt").write_text("u\n")
    (demo / "workflow/rules/base.smk").write_text("# ignored\n")
    assert gitutil.project_prefix(demo) == "demo"
    patch = gitutil.patch(demo, extra=["workflow/rules/base.smk"])
    assert patch and not patch["truncated"] and patch["data"]
    clone = tmp_path / "clone"
    run_git(tmp_path, "clone", "-q", str(outer), str(clone))
    subprocess.run(["git", "-C", str(clone), "apply", "--binary"], input=patch["data"], check=True)
    assert (clone / "demo/tracked.txt").read_text() == "v2\n"
    assert (clone / "demo/untracked.txt").read_text() == "u\n"
    assert (clone / "demo/workflow/rules/base.smk").read_text() == "# ignored\n"
    assert not (clone / "workflow/rules/base.smk").exists()


def test_nested_project_excludes_unrelated_sibling_untracked_files(tmp_path):
    outer = create_repository(tmp_path / "outer")
    demo = outer / "demo"
    demo.mkdir()
    (demo / "tracked.txt").write_text("v1\n")
    run_git(outer, "add", "-A")
    run_git(outer, "commit", "-qm", "demo")
    (outer / "other").mkdir()
    (outer / "other/notes.txt").write_text("secret outside project\n")
    (outer / "other/big.bin").write_bytes(b"\0" * 8192)
    assert not gitutil.is_dirty(demo)
    assert gitutil.patch(demo, max_bytes=2048) is None
    (outer / ".git/info/exclude").write_text("demo/ignored.smk\n")
    (demo / "ignored.smk").write_text("# small\n")
    patch = gitutil.patch(demo, max_bytes=2048, extra=["ignored.smk"])
    assert patch and not patch["truncated"] and patch["data"]
    assert b"other/notes.txt" not in patch["data"] and b"other/big.bin" not in patch["data"]
    assert b"demo/ignored.smk" in patch["data"]


def test_quoted_accented_and_tab_filenames_handled_raw(tmp_path):
    root = create_repository(tmp_path / "p")
    (root / ".git/info/exclude").write_text("citt*.smk\ntab*\n")
    (root / "città.smk").write_text("accented\n")
    (root / "tab\tname space.smk").write_text("tabbed\n")
    found = dict(gitutil.ignored(root, [root / "città.smk", root / "tab\tname space.smk"]))
    assert set(found) == {"città.smk", "tab\tname space.smk"}
    dirty = gitutil.dirty_paths(root, [root / "città.smk", root / "tab\tname space.smk"])
    assert any("città.smk" in dirty_entry for dirty_entry in dirty) and any(
        "tab\tname space.smk" in dirty_entry for dirty_entry in dirty
    )
    patch = gitutil.patch(root, extra=[root / "città.smk", root / "tab\tname space.smk"])
    assert patch and patch["data"]
    clone = tmp_path / "clone"
    run_git(tmp_path, "clone", "-q", str(root), str(clone))
    subprocess.run(["git", "-C", str(clone), "apply", "--binary"], input=patch["data"], check=True)
    assert (clone / "città.smk").read_text() == "accented\n"
    assert (clone / "tab\tname space.smk").read_text() == "tabbed\n"


def test_hidden_changes_skip_worktree_and_assume_unchanged(tmp_path):
    root = create_repository(tmp_path / "p")
    (root / "b.txt").write_text("b\n")
    run_git(root, "add", "-A")
    run_git(root, "commit", "-qm", "add b")
    run_git(root, "update-index", "--skip-worktree", "a.txt")
    run_git(root, "update-index", "--assume-unchanged", "b.txt")
    (root / "a.txt").write_text("a edited\n")
    (root / "b.txt").write_text("b edited\n")
    assert gitutil.is_dirty(root)
    assert sorted(gitutil.hidden_changes(root)) == ["a.txt", "b.txt"]
    assert len(gitutil.dirty_paths(root, [root / "a.txt", root / "b.txt"])) == 2
    patch = gitutil.patch(root)
    assert patch and patch["data"]
    # real index flags untouched
    index_entries = gitutil.git(root, "ls-files", "-v").splitlines()
    assert "S a.txt" in index_entries and "h b.txt" in index_entries
    clone = tmp_path / "clone"
    run_git(tmp_path, "clone", "-q", str(root), str(clone))
    subprocess.run(["git", "-C", str(clone), "apply", "--binary"], input=patch["data"], check=True)
    assert (clone / "a.txt").read_text() == "a edited\n"
    assert (clone / "b.txt").read_text() == "b edited\n"


def test_resolve_chain_absent_parent_and_deleted_parent_dir(tmp_path):
    import os
    import shutil

    root = create_repository(tmp_path / "p")
    # Absent optional file inside absent parent directory is NOT a broken symlink
    entries, final, resolution_error = gitutil.resolve_chain(root, root / "workflow/rules/base.smk")
    assert resolution_error is None and final is None and entries == [root.resolve() / "workflow/rules/base.smk"]
    assert gitutil.dirty_paths(root, [root / "workflow/rules/base.smk"]) == []

    # Valid directory symlink + absent optional leaf is NOT a broken symlink
    (root / "shared_rules").mkdir()
    (root / "workflow").mkdir()
    os.symlink("../shared_rules", root / "workflow/rules")
    _e, missing_leaf_target, missing_leaf_error = gitutil.resolve_chain(root, root / "workflow/rules/base.smk")
    assert missing_leaf_error is None and missing_leaf_target is None

    # Dangling file symlink IS still a broken symlink
    os.symlink("missing.smk", root / "workflow/broken.smk")
    _e, _f, broken_link_error = gitutil.resolve_chain(root, root / "workflow/broken.smk")
    assert broken_link_error == "broken"

    # Deleting a whole tracked directory is detected as dirty (not misreported as broken symlink)
    (root / "tracked_dir").mkdir()
    (root / "tracked_dir/base.smk").write_text("# hi\n")
    run_git(root, "add", "tracked_dir")
    run_git(root, "commit", "-qm", "add tracked_dir")
    shutil.rmtree(root / "tracked_dir")
    dirty = gitutil.dirty_paths(root, [root / "tracked_dir/base.smk"])
    assert any(
        "tracked_dir/base.smk" in dirty_entry and "broken symlink" not in dirty_entry for dirty_entry in dirty
    )


def test_ignored_and_txn_refuse_ignored_file_in_missing_parent_dir(tmp_path):
    import pytest

    from snakemolt.errors import SnakemoltError
    from snakemolt.project import Project
    from snakemolt.txn import Transaction

    root = create_repository(tmp_path / "p")
    (root / ".gitignore").write_text("config/lineage/\n*.smk\n")
    run_git(root, "add", ".gitignore")
    run_git(root, "commit", "-qm", "ignore")
    new_lineage_file = root / "config/lineage/kid.yaml"
    new_rule = root / "workflow/rules/kid.smk"
    found = dict(gitutil.ignored(root, [new_lineage_file, new_rule]))
    assert set(found) == {"config/lineage/kid.yaml", "workflow/rules/kid.smk"}
    with pytest.raises(SnakemoltError, match=r"ignored by Git"):
        with Transaction(Project(root), "derive") as transaction:
            transaction.write(new_lineage_file, "analysis: kid\n")


def test_resolve_chain_symlinked_prefix_and_dotdot_after_dir_symlink(tmp_path):
    import os

    root = create_repository(tmp_path / "real_repo")
    alias = tmp_path / "alias_repo"
    os.symlink(root.resolve(), alias)
    top = gitutil.toplevel(alias)
    _entries, final, resolution_error = gitutil.resolve_chain(top, alias / "a.txt")
    assert resolution_error is None and final == root.resolve() / "a.txt"
    assert gitutil.dirty_paths(alias, [alias / "a.txt"]) == []

    # .. after a directory symlink must be evaluated in POSIX order, not collapsed before walking
    outside = tmp_path / "outside/inner/d"
    outside.mkdir(parents=True)
    (root / "sub").mkdir()
    os.symlink(outside, root / "sub/link2")
    _e, _f, outside_link_error = gitutil.resolve_chain(root, root / "sub/link2/../secret.yaml")
    assert outside_link_error == "outside"


def test_patch_flagged_path_when_parent_dir_replaced_by_symlink(tmp_path):
    import os
    import shutil

    root = create_repository(tmp_path / "p")
    (root / "sub").mkdir()
    (root / "sub/f.txt").write_text("v1\n")
    run_git(root, "add", "sub")
    run_git(root, "commit", "-qm", "add sub")
    run_git(root, "update-index", "--assume-unchanged", "sub/f.txt")
    external_dir = tmp_path / "ext"
    external_dir.mkdir()
    (external_dir / "f.txt").write_text("external\n")
    shutil.rmtree(root / "sub")
    os.symlink(external_dir, root / "sub")
    patch = gitutil.patch(root)
    assert patch is not None

    # Replacing sub with an internal directory symlink must still treat sub/f.txt as in HEAD
    (root / "other").mkdir()
    (root / "other/f.txt").write_text("other\n")
    (root / "sub").unlink()
    os.symlink("other", root / "sub")
    internal_link_patch = gitutil.patch(root)
    assert internal_link_patch is not None and not any(
        untracked_entry["path"] == "sub/f.txt" for untracked_entry in internal_link_patch["untracked"]
    )


def test_dirty_paths_symlink_into_nested_repo(tmp_path):
    import os

    root = create_repository(tmp_path / "proj")
    create_repository(root / "nested")
    os.symlink("nested/a.txt", root / "link.txt")
    run_git(root, "add", "link.txt")
    run_git(root, "commit", "-qm", "add link")
    dirty_nested_paths = gitutil.dirty_paths(root, [root / "link.txt"])
    assert any("untracked Git repository" in dirty_entry for dirty_entry in dirty_nested_paths)


def test_lineage_content_blob_returns_none_on_outside_links(tmp_path):
    import os

    from snakemolt import lineage

    root = create_repository(tmp_path / "p")
    external_file = tmp_path / "outside.yaml"
    external_file.write_text("x: 1\n")
    external_dir = tmp_path / "outside_dir"
    external_dir.mkdir()
    (external_dir / "f.yaml").write_text("y: 2\n")
    os.symlink(external_file, root / "ext.yaml")
    os.symlink(external_dir, root / "ext_dir")
    run_git(root, "add", "ext.yaml", "ext_dir")
    run_git(root, "commit", "-qm", "links")
    assert lineage._content_blob(root, root / "ext.yaml") is None
    assert lineage._content_blob(root, root / "ext_dir/f.yaml") is None


def test_external_untracked_links_detects_untracked_nested_repo(tmp_path):
    import os

    outer = create_repository(tmp_path / "outer")
    demo = outer / "demo"
    (demo / "config").mkdir(parents=True)
    subrepo = create_repository(outer / "subrepo")
    os.symlink("../../subrepo/a.txt", demo / "config/sub.yaml")
    run_git(outer, "add", "demo")
    run_git(outer, "commit", "-qm", "demo link")
    external_links = gitutil.external_untracked_links(demo, [demo / "config/sub.yaml"])
    assert subrepo.resolve() in external_links
    patch = gitutil.patch(demo, extra=external_links)
    assert patch and any(
        untracked_entry.get("repository") and "subrepo" in untracked_entry["path"]
        for untracked_entry in patch["untracked"]
    )


def test_git_pathspec_treats_glob_metacharacters_literally(tmp_path):
    import os

    root = create_repository(tmp_path / "p")
    (root / "a[1].txt").write_text("lit\n")
    (root / "a1.txt").write_text("other\n")
    os.symlink("a[1].txt", root / "l[1].txt")
    run_git(root, "add", "-A")
    run_git(root, "commit", "-qm", "glob chars")
    assert gitutil.is_committed(root, root / "a[1].txt")
    assert gitutil.dirty_paths(root, [root / "a[1].txt", root / "l[1].txt"]) == []
    # Modifying a1.txt must not falsely mark literal a[1].txt dirty
    (root / "a1.txt").write_text("changed\n")
    assert gitutil.dirty_paths(root, [root / "a[1].txt"]) == []


def test_directory_symlink_loop_does_not_crash_gitutil(tmp_path):
    import os

    root = create_repository(tmp_path / "p")
    os.symlink("loop", root / "loop")
    target = root / "loop/a.yaml"
    dirty = gitutil.dirty_paths(root, [target])
    assert any("symlink loop" in dirty_entry for dirty_entry in dirty)
    dirty_nofollow = gitutil.dirty_paths(root, [target], follow_links=False)
    assert any("symlink loop" in dirty_entry for dirty_entry in dirty_nofollow)
    assert gitutil.ignored(root, [target], follow_links=True) == []
    assert gitutil.ignored(root, [target], follow_links=False) == []
    assert gitutil.flagged_paths(root, [target]) == []


def test_crlf_file_with_text_auto_is_not_reported_as_hidden_edit(tmp_path):
    from snakemolt.project import Project
    from snakemolt.txn import Transaction

    root = create_repository(tmp_path / "p")
    (root / "config").mkdir()
    (root / "config/c.yaml").write_bytes(b"a: 1\r\n")
    run_git(root, "add", "config/c.yaml")
    run_git(root, "commit", "-qm", "crlf")
    (root / ".gitattributes").write_text("*.yaml text=auto\n")
    run_git(root, "add", ".gitattributes")
    run_git(root, "commit", "-qm", "attrs")
    assert gitutil.git(root, "status", "--porcelain") == ""
    assert gitutil.dirty_paths(root, [root / "config/c.yaml"]) == []
    assert gitutil.is_committed(root, root / "config/c.yaml") is True
    with Transaction(Project(root), "delete c") as transaction:
        transaction.require_committed([root / "config/c.yaml"], "recoverable")


def test_symlink_add_patch_wraps_git_failure_as_snakemolt_error(tmp_path):
    import pytest

    from snakemolt.errors import SnakemoltError

    root = create_repository(tmp_path / "p")
    with pytest.raises(SnakemoltError):
        gitutil._symlink_add_patch(root, ".git/evil", b"target")


def test_main_worktree_with_nested_project_and_missing_marker(tmp_path):
    assert gitutil.main_worktree(tmp_path) is None
    root = create_repository(tmp_path / "main checkout")
    (root / "nested").mkdir()
    for repo_dir in (root, root / "nested"):
        (repo_dir / "snakemolt.toml").touch()
    run_git(root, "add", "-A")
    run_git(root, "commit", "-qm", "projects")
    other = tmp_path / "other"
    run_git(root, "worktree", "add", "--detach", str(other))
    assert gitutil.main_worktree(root) is None
    assert gitutil.main_worktree(other) == root.resolve()
    assert gitutil.main_worktree(other / "nested") == root.resolve() / "nested"
    (root / "nested/snakemolt.toml").unlink()
    assert gitutil.main_worktree(other / "nested") is None


def test_main_worktree_does_not_pick_a_bare_repos_first_linked_checkout(tmp_path):
    root = create_repository(tmp_path / "main")
    (root / "snakemolt.toml").touch()
    run_git(root, "add", "-A")
    run_git(root, "commit", "-qm", "project")
    bare = tmp_path / "bare"
    run_git(root, "clone", "--bare", str(root), str(bare))
    for name in ("one", "two"):
        run_git(bare, "worktree", "add", "--detach", str(tmp_path / name))
    assert gitutil.main_worktree(bare) is None
    assert gitutil.main_worktree(tmp_path / "two") is None


def test_submodule_checkout_is_not_a_linked_worktree(tmp_path):
    root = create_repository(tmp_path / "main")
    module = create_repository(tmp_path / "module")
    (module / "snakemolt.toml").touch()
    run_git(module, "add", "-A")
    run_git(module, "commit", "-qm", "project")
    run_git(root, "-c", "protocol.file.allow=always", "submodule", "add", "-q", str(module), "m")
    assert gitutil.main_worktree(root / "m") is None


@pytest.mark.parametrize("how", ["moved", "copied"])
def test_moved_or_copied_worktree_is_refused(tmp_path, how):
    original, project = create_repository(tmp_path / "p"), tmp_path / "q"
    run_git(original, "worktree", "add", "-q", "-b", "workspace/t", "worktrees/t")
    gitutil.require_usable_checkout(original / "worktrees/t")
    if how == "moved":
        original.rename(project)
    else:
        shutil.copytree(original, project, symlinks=True)
    workspace = project / "worktrees/t"
    assert not gitutil.is_connected(workspace)
    with pytest.raises(SnakemoltError, match="snakemolt workspace list"):
        gitutil.require_usable_checkout(workspace)
    gitutil.require_usable_checkout(project)
    run_git(project, "worktree", "repair", "worktrees/t")
    assert gitutil.is_connected(workspace)


def test_moved_worktree_outside_the_project_names_the_git_command(tmp_path):
    root = create_repository(tmp_path / "p")
    run_git(root, "worktree", "add", "-q", "-b", "t", "../t")
    root.rename(tmp_path / "q")
    with pytest.raises(SnakemoltError, match="git worktree repair .*/t"):
        gitutil.require_usable_checkout(tmp_path / "t")


def test_other_checkouts_count_as_connected(tmp_path):
    root = create_repository(tmp_path / "main")
    module = create_repository(tmp_path / "module")
    run_git(root, "-c", "protocol.file.allow=always", "submodule", "add", "-q", str(module), "m")
    (tmp_path / "plain").mkdir()
    for checkout in (root, root / "m", tmp_path / "plain", tmp_path / "missing"):
        assert gitutil.is_connected(checkout)


def test_current_branch(tmp_path):
    root = create_repository(tmp_path / "p")
    run_git(root, "checkout", "-qb", "workspace/x")
    assert gitutil.current_branch(root) == "workspace/x"
    run_git(root, "checkout", "-q", "--detach")
    assert gitutil.current_branch(root) is None


def test_exclude_adds_a_pattern_once_for_all_checkouts(tmp_path):
    root = create_repository(tmp_path / "p")
    run_git(root, "worktree", "add", "-q", "-b", "t", "../t")
    exclude_file = root / ".git/info/exclude"
    exclude_file.write_text("no newline at the end")
    gitutil.exclude(tmp_path / "t", "/data")
    gitutil.exclude(root, "/data")
    assert exclude_file.read_text() == "no newline at the end\n/data\n"
    exclude_file.unlink()
    exclude_file.parent.rmdir()
    gitutil.exclude(root, "/data")
    assert exclude_file.read_text() == "/data\n"


def test_changes_lists_files_and_marks_a_nested_repository(tmp_path):
    root = create_repository(tmp_path / "p")
    create_repository(root / "mod")
    (root / "new").mkdir()
    (root / "new/è [1].txt").write_text("new\n")
    (root / "a.txt").unlink()
    assert sorted(gitutil.changes(root)) == [(" D", "a.txt"), ("??", "mod/"), ("??", "new/è [1].txt")]


def test_run_shown_prints_the_command_first(tmp_path, capsys):
    root = create_repository(tmp_path / "p")
    gitutil.run_shown(root, "branch", "-m", "new name".replace(" ", "-"))
    with pytest.raises(SnakemoltError):
        gitutil.run_shown(root, "checkout", "no such branch")
    assert capsys.readouterr().out == "  git branch -m new-name\n  git checkout 'no such branch'\n"
