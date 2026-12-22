import os
import re

import pytest

from snakemolt import yamlio

pytestmark = pytest.mark.integration


def scheduled_rules(command_result):
    return sorted(
        {
            line.split()[1].rstrip(":")
            for line in (command_result.stdout + command_result.stderr).splitlines()
            if line.startswith("rule ")
        }
    )


def create_parent_and_child(project):
    """par (min_length 3, overrides top_words) -> kid (overrides par's version)."""
    project.snakemolt("new", "par")
    project.append("config/par.yaml", "count:\n  min_length: 3\n")
    project.commit()
    project.snakemolt("derive", "par", "kid")
    project.snakemolt("override", "par", "stats_top_words")
    project.append("workflow/rules/par.smk", "    params:\n        n=3\n")
    project.commit()
    project.snakemolt("override", "kid", "stats_top_words")
    project.append("workflow/rules/kid.smk", "    params:\n        n=1\n")
    project.commit()


def transaction_state(project):
    """Tracked changes plus leftovers of a transaction."""
    status = project.git("status", "--porcelain")
    leftovers = sorted(entry.name for entry in (project.root / "results").glob(".snakemolt-*"))
    journal = project.root / ".snakemolt" / "journal"
    pending = sorted(entry.name for entry in journal.iterdir()) if journal.is_dir() else []
    return status, leftovers, pending


def test_freeze_snapshots_and_detaches(example):
    project = example
    create_parent_and_child(project)
    project.snakemake("kid")
    command_output = project.snakemolt("freeze", "kid").stdout
    assert "Froze 'kid' from par" in command_output and "git add" in command_output
    frozen_config = yamlio.load(project.root / "config/kid.yaml")
    assert frozen_config["frozen_from"] == "par"
    assert (
        frozen_config["count"] == {"min_length": 3}
        and frozen_config["stats"] == {"top_n": 5}
        and frozen_config["samples"] == ["s1", "s2", "s3"]
    )
    rules = project.read("workflow/rules/kid.smk")
    assert "# >>> snakemolt: copied from workflow/rules/par.smk" in rules
    assert rules.index("as stats_top_words_par") < rules.index("as stats_top_words_kid")
    events = yamlio.load(project.root / "config/lineage/kid.yaml")["events"]
    assert events[-1]["type"] == "freeze" and events[-1]["rules"] == ["stats_top_words_kid"]
    assert events[-1]["copied"] == ["workflow/rules/par.smk"]
    project.commit()

    # same rules, same values: nothing to redo
    assert "Nothing to be done" in project.snakemake("kid", "-n").stdout
    assert "stats_top_words_kid" in scheduled_rules(project.snakemake("kid", "-n", "--forceall"))

    # later changes to the parent and the defaults do not reach the frozen analysis
    project.append("config/par.yaml", "stats:\n  top_n: 2\n")
    project.write("workflow/rules/par.smk", project.read("workflow/rules/par.smk").replace("n=3", "n=4"))
    project.write("config/defaults.yaml", project.read("config/defaults.yaml").replace("top_n: 5", "top_n: 7"))
    project.commit()
    assert "Nothing to be done" in project.snakemake("kid", "-n").stdout
    assert "# frozen snapshot" in project.snakemolt("show-config", "kid").stdout
    assert "[frozen" in project.snakemolt("tree").stdout

    command_result = project.snakemolt("freeze", "kid", check=False)
    assert command_result.returncode == 2 and "already frozen" in command_result.stderr
    assert project.snakemolt("check").returncode == 0


def test_freeze_root_and_live_child(example):
    project = example
    project.snakemolt("new", "base")
    project.append("config/base.yaml", "stats:\n  top_n: 2\n")
    project.commit()
    project.snakemolt("derive", "base", "child")
    project.commit()
    before = project.snakemolt("show-config", "child", "--plain").stdout
    command_output = project.snakemolt("freeze", "base").stdout
    assert "from config/defaults.yaml" in command_output and "Live children (child)" in command_output
    assert yamlio.load(project.root / "config/base.yaml")["frozen_from"] is None
    assert not (project.root / "workflow/rules/base.smk").exists()  # nothing to copy
    project.commit()
    # the child's effective configuration is unchanged, but defaults no longer reach it
    assert project.snakemolt("show-config", "child", "--plain").stdout == before
    project.write(
        "config/defaults.yaml", project.read("config/defaults.yaml").replace("min_length: 1", "min_length: 9")
    )
    project.commit()
    assert project.snakemolt("show-config", "child", "--plain").stdout == before
    project.snakemake("child")
    assert project.snakemolt("check").returncode == 0


def test_freeze_preconditions(example):
    project = example
    create_parent_and_child(project)
    project.append("workflow/rules/par.smk", "# uncommitted\n")
    command_result = project.snakemolt("freeze", "kid", check=False)
    assert (
        command_result.returncode == 2
        and "uncommitted changes" in command_result.stderr
        and "workflow/rules/par.smk" in command_result.stderr
    )
    project.git("checkout", "--", "workflow/rules/par.smk")
    project.append("config/kid.yaml", "stats:\n  top_n: zero\n")
    project.commit()
    command_result = project.snakemolt("freeze", "kid", check=False)
    assert command_result.returncode == 2 and "invalid /stats/top_n" in command_result.stderr
    project.git("checkout", "HEAD~1", "--", "config/kid.yaml")
    project.commit()
    (project.root / "results/kid/.snakemake/locks").mkdir(parents=True)
    (project.root / "results/kid/.snakemake/locks/0.input.lock").write_text("x")
    command_result = project.snakemolt("freeze", "kid", check=False)
    assert command_result.returncode == 2 and "snakemake --unlock" in command_result.stderr
    assert transaction_state(project) == ("", [], [])


FREEZE_FAULT_POINTS = [
    "before-apply",
    "after-write:config/kid.yaml",
    "after-write:workflow/rules/kid.smk",
    "before-move",
]


@pytest.mark.parametrize("point", FREEZE_FAULT_POINTS)
def test_freeze_fault_rolls_back(example, point):
    project = example
    create_parent_and_child(project)
    command_result = project.snakemolt("freeze", "kid", check=False, extra_env={"SNAKEMOLT_FAULT_AT": point})
    assert command_result.returncode != 0 and "injected fault" in command_result.stderr
    assert transaction_state(project) == ("", [], [])


@pytest.mark.parametrize("point", [point for point in FREEZE_FAULT_POINTS if point != "before-move"])
def test_freeze_crash_is_recovered(example, point):
    project = example
    create_parent_and_child(project)
    command_result = project.snakemolt(
        "freeze", "kid", check=False, extra_env={"SNAKEMOLT_FAULT_AT": point, "SNAKEMOLT_FAULT_MODE": "crash"}
    )
    assert command_result.returncode == 99
    command_result = project.snakemolt("freeze", "kid")
    assert "rolled back the unfinished operation 'freeze kid'" in command_result.stderr
    assert yamlio.load(project.root / "config/kid.yaml")["frozen_from"] == "par"
    status, leftovers, pending = transaction_state(project)
    assert leftovers == [] and pending == []
    assert sorted(line[3:] for line in status.splitlines()) == [
        "config/kid.yaml",
        "config/lineage/kid.yaml",
        "workflow/rules/kid.smk",
    ]


def test_freeze_crash_after_the_last_write_is_finished(example):
    project = example
    create_parent_and_child(project)
    project.snakemolt(
        "freeze", "kid", check=False, extra_env={"SNAKEMOLT_FAULT_AT": "before-move", "SNAKEMOLT_FAULT_MODE": "crash"}
    )
    project.commit()  # the files looked complete, so the user committed them
    recovery = project.snakemolt("restore")
    assert "finished the interrupted operation 'freeze kid'" in recovery.stderr
    assert yamlio.load(project.root / "config/kid.yaml")["frozen_from"] == "par"
    assert transaction_state(project) == ("", [], [])


def test_freeze_fault_after_done_keeps_change(example):
    project = example
    create_parent_and_child(project)
    command_result = project.snakemolt("freeze", "kid", check=False, extra_env={"SNAKEMOLT_FAULT_AT": "after-done"})
    assert command_result.returncode != 0
    assert yamlio.load(project.root / "config/kid.yaml")["frozen_from"] == "par"
    assert transaction_state(project)[1:] == ([], [])


@pytest.mark.parametrize("point", ["before-move", "after-move:b"])
def test_derive_crash_after_the_last_write_keeps_the_child(example, point):
    project = example
    project.snakemolt("new", "a")
    project.commit()
    command_result = project.snakemolt(
        "derive", "a", "b", check=False, extra_env={"SNAKEMOLT_FAULT_AT": point, "SNAKEMOLT_FAULT_MODE": "crash"}
    )
    assert command_result.returncode == 99
    # The command never reported success, so the state must be visible and 'run' must not build on it.
    pending = "'derive a b' was interrupted"
    assert pending in project.snakemolt("tree").stderr
    check_result = project.snakemolt("check", check=False)
    assert check_result.returncode == 1 and pending in check_result.stdout
    run_result = project.snakemolt("run", "b", "-c1", check=False)
    assert run_result.returncode == 2 and pending in run_result.stderr
    # Plain snakemake does not see the journal: what it builds must survive the recovery.
    if point == "after-move:b":
        project.snakemake("b")
    project.append("config/b.yaml", "# edited after the crash\n")
    project.commit()
    recovery = project.snakemolt("new", "c")
    assert "finished the interrupted operation 'derive a b'" in recovery.stderr
    assert project.git("status", "--porcelain").strip() == "?? config/c.yaml"
    assert (project.root / "results/b/workflow").is_symlink()
    if point == "after-move:b":
        assert (project.root / "results/b/results/stats/top_words.tsv").is_file()
    assert transaction_state(project)[1:] == ([], [])
    assert "interrupted" not in project.snakemolt("tree").stderr
    project.snakemolt("run", "b", "-c1")


def test_derive_crash_while_writing_is_rolled_back(example):
    project = example
    project.snakemolt("new", "a")
    project.commit()
    project.snakemolt(
        "derive",
        "a",
        "b",
        check=False,
        extra_env={"SNAKEMOLT_FAULT_AT": "after-write:config/b.yaml", "SNAKEMOLT_FAULT_MODE": "crash"},
    )
    recovery = project.snakemolt("new", "c")
    assert "rolled back the unfinished operation 'derive a b'" in recovery.stderr
    assert not (project.root / "results/b").exists() and not (project.root / "config/b.yaml").exists()


def crash(project, point, *command):
    command_result = project.snakemolt(
        *command, check=False, extra_env={"SNAKEMOLT_FAULT_AT": point, "SNAKEMOLT_FAULT_MODE": "crash"}
    )
    assert command_result.returncode == 99


@pytest.mark.parametrize("committed", [False, True])
@pytest.mark.parametrize(
    "point, command, edited",
    [
        ("after-write:config/par.yaml", ("promote", "kid"), "config/par.yaml"),  # already written
        ("after-write:config/par.yaml", ("promote", "kid"), "config/kid.yaml"),  # not written yet
        ("after-write:config/new.yaml", ("derive", "par", "new"), "config/new.yaml"),  # created
    ],
)
def test_undoing_a_crashed_command_keeps_later_edits(example, tmp_path, point, command, edited, committed):
    project = example
    project.snakemolt("new", "par")
    project.commit()
    project.snakemolt("derive", "par", "kid")
    project.append("config/kid.yaml", "count:\n  min_length: 3\n")
    project.commit()
    path = project.root / edited
    before = path.read_text() if path.exists() else None
    crash(project, point, *command)
    project.append(edited, "# edited after the crash\n")
    if committed:
        project.commit()
    mine = path.read_text()

    refused = project.snakemolt("restore", check=False)
    assert path.exists() and path.read_text() == mine
    assert refused.returncode == 2
    assert "changed after it was interrupted" in refused.stderr and f"  {edited}\n" in refused.stderr
    assert "Run 'snakemolt restore' to undo it" in project.snakemolt("tree").stderr

    path.rename(tmp_path / "mine.yaml")
    assert f"rolled back the unfinished operation '{' '.join(command)}'" in project.snakemolt("restore").stderr
    assert (path.read_text() if path.exists() else None) == before
    assert transaction_state(project)[1:] == ([], [])


def test_warning_says_that_a_complete_command_will_be_finished(example):
    project = example
    create_parent_and_child(project)
    crash(project, "before-move", "derive", "par", "new")
    assert "Run 'snakemolt restore' to finish it" in project.snakemolt("tree").stderr


def test_recovery_does_not_bring_back_a_discarded_analysis(example):
    project = example
    create_parent_and_child(project)
    crash(project, "before-move", "derive", "par", "new")
    (project.root / "config/new.yaml").unlink()
    (project.root / "config/lineage/new.yaml").unlink()
    project.snakemolt("restore")
    assert not (project.root / "results/new").exists()
    assert transaction_state(project) == ("", [], [])


def test_restore_uses_the_analyses_left_after_recovery(example):
    project = example
    project.snakemolt("new", "par")
    project.commit()
    crash(project, "after-write:config/new.yaml", "derive", "par", "new")
    project.snakemolt("restore")
    assert not (project.root / "config/new.yaml").exists() and not (project.root / "results/new").exists()

    crash(project, "after-delete:config/par.yaml", "delete", "par")  # no analysis is left
    assert "rolled back the unfinished operation 'delete par'" in project.snakemolt("restore").stderr
    assert (project.root / "config/par.yaml").is_file()
    assert transaction_state(project) == ("", [], [])


@pytest.mark.parametrize("command", [("tree",), ("check",), ("run", "par", "-n"), ("restore",)])
def test_unreadable_journal_is_reported(example, command):
    project = example
    create_parent_and_child(project)
    project.write(".snakemolt/journal/abcd/plan.json", "")
    command_result = project.snakemolt(*command, check=False)
    output = command_result.stdout + command_result.stderr
    assert ".snakemolt/journal/abcd" in output and "Traceback" not in output
    assert command_result.returncode == {"tree": 0, "check": 1}.get(command[0], 2)
    assert (project.root / ".snakemolt/journal/abcd").is_dir()


def test_journal_of_a_running_command_is_not_reported(example):
    import fcntl

    project = example
    project.write(".snakemolt/journal/abcd/plan.json", '{"operation": "derive a b", "state": "applying"}')
    with open(project.root / ".snakemolt/lock", "w") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        assert "interrupted" not in project.snakemolt("tree").stderr
    assert "interrupted" in project.snakemolt("tree").stderr


# --- check -----------------------------------------------------------------------------


def check_output_lines(command_result):
    return (command_result.stdout + command_result.stderr).splitlines()


def test_check_finds_schema_drift_in_frozen_snapshot(example):
    project = example
    create_parent_and_child(project)
    project.snakemolt("freeze", "kid")
    project.commit()
    schema = "workflow/modules/stats/workflow/schemas/config.schema.yaml"
    project.write(
        schema,
        project.read(schema).replace(
            "      top_n: {type: integer, minimum: 1}\n    required: [top_n]",
            "      top_n: {type: integer, minimum: 1}\n      min_count: {type: integer}\n    required: [top_n, min_count]",
        ),
    )
    project.write(
        "config/defaults.yaml",
        project.read("config/defaults.yaml").replace("top_n: 5", "top_n: 5\n  min_count: 2"),
    )
    project.commit()
    command_result = project.snakemolt("check", check=False)
    assert command_result.returncode == 1
    assert "error: analysis kid: missing /stats/min_count (defaults.yaml: 2)" in check_output_lines(command_result)
    assert not any("analysis par" in line for line in check_output_lines(command_result))
    # the run stops at load with the same message
    command_result = project.snakemake("kid", "-n", check=False)
    assert (
        command_result.returncode != 0
        and "missing /stats/min_count (defaults.yaml: 2)" in command_result.stdout + command_result.stderr
    )


def test_check_finds_inconsistencies(example):
    project = example
    project.snakemolt("new", "a")
    project.snakemolt("new", "other")
    project.commit()
    project.snakemolt("derive", "a", "b")
    project.commit()
    assert project.snakemolt("check").returncode == 0

    project.write("config/b.yaml", "parent: other\n")  # re-parented by hand
    project.write(
        "config/defaults.yaml",
        re.sub(r"stats:.*\n  top_n:.*\n", "stats: {}\n", project.read("config/defaults.yaml")),
    )
    project.write(
        "environment.yaml",
        project.read("environment.yaml").replace("snakemake-minimal ==", "snakemake-minimal ==0.0.0#"),
    )
    project.write("workflow/rules/a.smk", "# >>> snakemolt: copied from workflow/rules/x.smk\n")
    os.remove(project.root / "results/a/config.yaml")
    os.symlink("../../config/other.yaml", project.root / "results/a/config.yaml")
    (project.root / "results/ghost").mkdir()
    os.symlink("../../workflow", project.root / "results/ghost/workflow")
    command_result = project.snakemolt("check", check=False)
    check_messages = check_output_lines(command_result)
    assert command_result.returncode == 1
    assert any(
        line.startswith(
            "error: analysis b: has parent 'other', but config/lineage/b.yaml says it was derived from 'a'"
        )
        for line in check_messages
    )
    assert "error: config/defaults.yaml: missing /stats/top_n" in check_messages
    assert any(line.startswith("error: environment.yaml: pins snakemake 0.0.0") for line in check_messages)
    assert "error: workflow/rules/a.smk: 1 copied-block start(s) but 0 end(s)." in check_messages
    assert "error: results/a/config.yaml: should be a link to ../../config/a.yaml." in check_messages
    assert any(
        line.startswith("warning: results/ghost: is a working directory of no analysis")
        for line in check_messages
    )


def test_check_warnings_do_not_fail(example):
    project = example
    project.snakemolt("new", "a")
    project.write("config/hand.yaml", "parent: a\n")  # a child written by hand: no lineage
    project.commit()
    command_result = project.snakemolt("check")
    assert command_result.returncode == 0
    assert any(
        line.startswith("warning: analysis hand: has parent a but no config/lineage/hand.yaml")
        for line in check_output_lines(command_result)
    )


def test_override_in_a_frozen_analysis_extends_the_copied_version(example):
    project = example
    project.snakemolt("new", "p")
    project.commit()
    project.snakemolt("override", "p", "count_words")
    project.commit()
    project.snakemolt("derive", "p", "k")
    project.commit()
    project.snakemolt("freeze", "k")
    project.commit()
    command_output = project.snakemolt("override", "k", "count_words").stdout
    assert "use rule count_words_p as count_words_k with:" in command_output
    assert project.snakemolt("override", "k", "count_words", check=False).returncode == 2  # now k owns one


def test_tree_shows_a_cycle_made_by_a_reused_name(example):
    project = example
    for command_args in (
        ("new", "a"),
        ("derive", "a", "b"),
        ("freeze", "b"),
        ("delete", "a", "--workdir"),
        ("derive", "b", "a"),
    ):
        project.snakemolt(*command_args)
        project.commit()
    tree_lines = project.snakemolt("tree").stdout.splitlines()
    assert tree_lines[0].startswith("b  [lineage cycle") and tree_lines[1].startswith("└── a")


def test_init_skips_finder_files(init_project):
    project = init_project()
    assert list(project.root.rglob(".DS_Store")) == []


def test_freeze_refuses_an_uncommitted_deletion(example):
    project = example
    project.snakemolt("new", "p")
    project.commit()
    project.snakemolt("derive", "p", "k")
    project.commit()
    (project.root / "config/lineage/k.yaml").unlink()
    command_result = project.snakemolt("freeze", "k", check=False)
    assert command_result.returncode == 2 and "config/lineage/k.yaml" in command_result.stderr


def test_freeze_keeps_an_override_below_copied_versions_without_a_blank_line(example):
    project = example
    project.snakemolt("new", "p")
    project.commit()
    project.snakemolt("override", "p", "stats_top_words")
    project.append("workflow/rules/p.smk", "    params:\n        n=3\n")
    project.commit()
    project.snakemolt("derive", "p", "k")
    project.write(
        "workflow/rules/k.smk",
        "#: @module: Child\nuse rule stats_top_words_p as stats_top_words_k with:\n"
        "    params:\n        n=2\n",
    )
    project.commit()
    project.snakemolt("freeze", "k")
    text = project.read("workflow/rules/k.smk")
    assert text.index("use rule stats_top_words as stats_top_words_p") < text.index("as stats_top_words_k")
    project.commit()
    project.snakemake("k")
    assert len(project.read("results/k/results/stats/top_words.tsv").splitlines()) == 3


@pytest.mark.parametrize("command", [["derive", "k", "g"], ["freeze", "k"], ["override", "g2", "count_words"]])
def test_uncommitted_deletion_of_a_rule_file_is_refused(example, command):
    project = example
    project.snakemolt("new", "p")
    project.commit()
    project.snakemolt("derive", "p", "k")
    project.write(
        "workflow/rules/k.smk",
        "#: @module: k\n\n#: @summary: x\nrule extra_k:\n"
        '    output: "results/extra.txt"\n    shell: "echo k > {output}"\n',
    )
    project.commit()
    project.snakemolt("derive", "k", "g2")
    project.commit()
    (project.root / "workflow/rules/k.smk").unlink()
    command_result = project.snakemolt(*command, check=False)
    assert command_result.returncode == 2 and "workflow/rules/k.smk" in command_result.stderr


def create_superseding_overrides(project):
    """kid replaces gp's version of stats_top_words, with @supersedes right below @module."""
    project.snakemolt("new", "gp")
    project.commit()
    project.snakemolt("override", "gp", "stats_top_words")
    project.append("workflow/rules/gp.smk", "    params:\n        n=3\n")
    project.commit()
    project.snakemolt("derive", "gp", "par")
    project.commit()
    project.snakemolt("derive", "par", "kid")
    project.write(
        "workflow/rules/kid.smk",
        "#: @module: kid\n#: @supersedes: stats_top_words_gp\n"
        "use rule stats_top_words as stats_top_words_kid with:\n    params:\n        n=1\n",
    )
    project.commit()
    project.snakemake("kid", "-n")


def test_freeze_keeps_supersedes_right_below_the_module_comment(example):
    project = example
    create_superseding_overrides(project)
    project.snakemolt("freeze", "kid")
    project.commit()
    project.snakemolt("check")
    project.snakemake("kid")
    assert len(project.read("results/kid/results/stats/top_words.tsv").splitlines()) == 2


def test_promote_keeps_supersedes_right_below_the_module_comment(example):
    project = example
    create_superseding_overrides(project)
    project.snakemolt("promote", "kid")
    assert (
        "#: @supersedes: stats_top_words_gp\nuse rule stats_top_words as stats_top_words_par"
        in project.read("workflow/rules/par.smk")
    )
    project.commit()
    project.snakemolt("check")


def split_header_at_blank_line(text):
    """The split of 8cae2ec: every comment line above the first statement went to the header."""
    head, _, rest = text.partition("use rule")
    return head, "use rule" + rest


def test_freeze_refuses_to_write_a_rule_file_it_breaks(example, monkeypatch):
    from snakemolt import lifecycle, overrides
    from snakemolt.errors import SnakemoltError
    from snakemolt.project import Project

    project = example
    create_superseding_overrides(project)
    before = project.read("workflow/rules/kid.smk")
    monkeypatch.setattr(overrides, "_split_header", split_header_at_blank_line)
    with pytest.raises(SnakemoltError, match="would leave workflow/rules/kid.smk unusable"):
        lifecycle.freeze(Project(project.root), "kid")
    assert project.read("workflow/rules/kid.smk") == before


def test_promote_blocks_a_parent_rule_file_it_breaks(example, monkeypatch):
    from snakemolt import overrides, promote
    from snakemolt.project import Project

    project = example
    create_superseding_overrides(project)
    monkeypatch.setattr(overrides, "_split_header", split_header_at_blank_line)
    monkeypatch.setattr(
        promote,
        "freeze_changes",
        lambda *unused_args: type("F", (), {"writes": {}, "event": {}, "stats": {}})(),
    )
    plan = promote.make_plan(Project(project.root), "kid")
    assert any(
        blocker.startswith("par's rule file after promotion: Competing overrides") for blocker in plan.blocked
    )


def test_backup_fault_leaves_original_untouched(example):
    project = example
    project.snakemolt("new", "par")
    project.commit()
    project.snakemolt("derive", "par", "kid")
    project.append("config/kid.yaml", "stats: {top_n: 2}\n")
    project.commit()
    original_config = project.read("config/kid.yaml")
    # Simulate an interrupted backup (exception and hard crash); rollback must never clobber original
    command_result = project.snakemolt(
        "freeze", "kid", check=False, extra_env={"SNAKEMOLT_FAULT_AT": "during-backup"}
    )
    assert command_result.returncode != 0 and project.read("config/kid.yaml") == original_config
    command_result = project.snakemolt(
        "freeze",
        "kid",
        check=False,
        extra_env={"SNAKEMOLT_FAULT_AT": "during-backup", "SNAKEMOLT_FAULT_MODE": "crash"},
    )
    assert command_result.returncode == 99 and project.read("config/kid.yaml") == original_config
    # Corrupt any leftover backup file in the crashed journal to prove recovery never restores from 'preparing'
    for backup_file in (project.root / ".snakemolt/journal").rglob("kid.yaml*"):
        backup_file.write_text("# TRUNC")
    recovery_result = project.snakemolt("freeze", "kid")
    assert "rolled back the unfinished operation 'freeze kid'" in recovery_result.stderr
    assert "frozen_from: par" in project.read("config/kid.yaml")
    assert "# TRUNC" not in project.read("config/kid.yaml")


def test_regular_file_at_modifications_smk_preserved(example):
    project = example
    project.snakemolt("new", "par")
    project.commit()
    project.snakemolt("derive", "par", "kid")
    project.commit()
    # Place regular files where modifications.smk symlinks would be created
    project.write("results/kid/modifications.smk", "# custom user note\n")
    project.write("results/par/modifications.smk", "# par note\n")
    override_output = project.snakemolt("override", "kid", "stats_top_words").stdout
    assert "not a symlink; kept it as is" in override_output
    assert project.read("results/kid/modifications.smk") == "# custom user note\n"
    project.append("workflow/rules/kid.smk", "    params:\n        n=2\n")
    project.commit()
    promotion_output = project.snakemolt("promote", "kid").stdout
    assert "results/par/modifications.smk already exists and is not a symlink" in promotion_output
    assert project.read("results/par/modifications.smk") == "# par note\n"
    assert project.read("results/kid/modifications.smk") == "# custom user note\n"


@pytest.mark.parametrize("flag", ["--assume-unchanged", "--skip-worktree"])
def test_freeze_refuses_clean_flagged_config_and_succeeds_when_cleared(example, tmp_path, flag):
    import subprocess

    from .conftest import WorkflowProject

    project = example
    project.snakemolt("new", "base")
    project.commit()
    project.git("update-index", flag, "config/base.yaml")
    command_result = project.snakemolt("freeze", "base", check=False)
    assert (
        command_result.returncode == 2
        and "Git index flags" in command_result.stderr
        and "config/base.yaml" in command_result.stderr
    )
    # Clear flag, freeze, commit, and verify frozen state survives in a clone
    project.git("update-index", flag.replace("--", "--no-"), "config/base.yaml")
    project.snakemolt("freeze", "base")
    project.git("add", "config/base.yaml", "config/lineage/base.yaml")
    project.git("commit", "-qm", "Freeze base")
    clone = tmp_path / "clone"
    subprocess.run(["git", "clone", "-q", str(project.root), str(clone)], check=True)
    cloned_project = WorkflowProject(clone)
    assert "frozen root" in cloned_project.snakemolt("show-config", "base").stdout
    assert cloned_project.snakemolt("check").returncode == 0


def test_failed_transaction_preserves_committed_symlink(example):
    import os

    project = example
    project.snakemolt("new", "base")
    (project.root / "defs").mkdir()
    (project.root / "config/base.yaml").rename(project.root / "defs/base.yaml")
    os.symlink("../defs/base.yaml", project.root / "config/base.yaml")
    project.commit()
    # Both exception rollback and crash recovery must preserve the symlink verbatim
    command_result = project.snakemolt(
        "freeze", "base", check=False, extra_env={"SNAKEMOLT_FAULT_AT": "before-apply"}
    )
    assert command_result.returncode != 0
    assert (project.root / "config/base.yaml").is_symlink()
    assert os.readlink(project.root / "config/base.yaml") == "../defs/base.yaml"
    assert project.git("status", "--porcelain") == ""

    command_result = project.snakemolt(
        "freeze",
        "base",
        check=False,
        extra_env={"SNAKEMOLT_FAULT_AT": "before-apply", "SNAKEMOLT_FAULT_MODE": "crash"},
    )
    assert command_result.returncode == 99
    # Next lifecycle command triggers recovery; ensure symlink is still intact before its own write fails
    project.snakemolt("restore")
    assert (project.root / "config/base.yaml").is_symlink()
    assert os.readlink(project.root / "config/base.yaml") == "../defs/base.yaml"
    assert project.git("status", "--porcelain") == ""


def test_check_reports_broken_rule_symlink_once_and_handles_bad_ref_and_defaults_key(example):
    import os

    project = example
    project.snakemolt("new", "base")
    project.commit()
    os.symlink("missing.smk", project.root / "workflow/rules/base.smk")
    command_result = project.snakemolt("check", check=False)
    broken_lines = [
        line
        for line in (command_result.stdout + command_result.stderr).splitlines()
        if "broken symlink" in line
    ]
    assert command_result.returncode == 1 and len(broken_lines) == 1
    (project.root / "workflow/rules/base.smk").unlink()

    project.append(
        "workflow/schemas/config.schema.yaml",
        "\nallOf:\n  - properties:\n      samples: {$ref: '#/$defs/absent'}\n",
    )
    unresolved_reference_result = project.snakemolt("check", check=False)
    assert (
        unresolved_reference_result.returncode == 1
        and "Traceback" not in unresolved_reference_result.stderr
        and "unresolved $ref" in unresolved_reference_result.stdout + unresolved_reference_result.stderr
    )

    project.git("checkout", "--", "workflow/schemas/config.schema.yaml")
    project.append("config/defaults.yaml", "\nmodes:\n  1: bad\n")
    invalid_defaults_result = project.snakemolt("check", check=False)
    assert (
        invalid_defaults_result.returncode == 1
        and "must be a string" in invalid_defaults_result.stdout + invalid_defaults_result.stderr
    )


def test_check_shared_broken_link_even_if_parent_invalid(example):
    project = example
    project.snakemolt("new", "base")
    project.commit()
    project.snakemolt("derive", "base", "kid")
    (project.root / "workflow/rules/base.smk").symlink_to("missing.smk")
    for invalid in (False, True):
        if invalid:
            project.append("config/base.yaml", "modes: {1: bad}\n")
        result = project.snakemolt("check", check=False)
        text = result.stdout + result.stderr
        assert result.returncode == 1 and text.count("broken symlink") == 1
        assert "workflow/rules/base.smk" in text
        if invalid:
            assert "mapping key" in text and "names parent 'base'" not in text
