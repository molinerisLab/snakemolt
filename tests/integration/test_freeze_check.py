import os
import re

import pytest

from snakemolt import yamlio

pytestmark = pytest.mark.integration


def chosen(r):
    return sorted({l.split()[1].rstrip(":") for l in (r.stdout + r.stderr).splitlines() if l.startswith("rule ")})


def par_kid(p):
    """par (min_length 3, overrides top_words) -> kid (overrides par's version)."""
    p.sm("new", "par")
    p.append("config/par.yaml", "count:\n  min_length: 3\n")
    p.commit()
    p.sm("derive", "par", "kid")
    p.sm("override", "par", "stats_top_words")
    p.append("workflow/rules/par.smk", "    params:\n        n=3\n")
    p.commit()
    p.sm("override", "kid", "stats_top_words")
    p.append("workflow/rules/kid.smk", "    params:\n        n=1\n")
    p.commit()


def tree_state(p):
    """Tracked changes plus leftovers of a transaction."""
    status = p.git("status", "--porcelain")
    leftovers = sorted(x.name for x in (p.root / "results").glob(".snakemolt-*"))
    journal = p.root / ".snakemolt" / "journal"
    pending = sorted(x.name for x in journal.iterdir()) if journal.is_dir() else []
    return status, leftovers, pending


def test_freeze_snapshots_and_detaches(example):
    p = example
    par_kid(p)
    p.snakemake("kid")
    out = p.sm("freeze", "kid").stdout
    assert "Froze 'kid' from par" in out and "git add" in out
    cfg = yamlio.load(p.root / "config/kid.yaml")
    assert cfg["frozen_from"] == "par"
    assert cfg["count"] == {"min_length": 3} and cfg["stats"] == {"top_n": 5} and cfg["samples"] == ["s1", "s2", "s3"]
    rules = p.read("workflow/rules/kid.smk")
    assert "# >>> snakemolt: copied from workflow/rules/par.smk" in rules
    assert rules.index("as stats_top_words_par") < rules.index("as stats_top_words_kid")
    events = yamlio.load(p.root / "config/lineage/kid.yaml")["events"]
    assert events[-1]["type"] == "freeze" and events[-1]["rules"] == ["stats_top_words_kid"]
    assert events[-1]["copied"] == ["workflow/rules/par.smk"]
    p.commit()

    # same rules, same values: nothing to redo
    assert "Nothing to be done" in p.snakemake("kid", "-n").stdout
    assert "stats_top_words_kid" in chosen(p.snakemake("kid", "-n", "--forceall"))

    # later changes to the parent and the defaults do not reach the frozen analysis
    p.append("config/par.yaml", "stats:\n  top_n: 2\n")
    p.write("workflow/rules/par.smk", p.read("workflow/rules/par.smk").replace("n=3", "n=4"))
    p.write("config/defaults.yaml", p.read("config/defaults.yaml").replace("top_n: 5", "top_n: 7"))
    p.commit()
    assert "Nothing to be done" in p.snakemake("kid", "-n").stdout
    assert "# frozen snapshot" in p.sm("show-config", "kid").stdout
    assert "[frozen" in p.sm("tree").stdout

    r = p.sm("freeze", "kid", check=False)
    assert r.returncode == 2 and "already frozen" in r.stderr
    assert p.sm("check").returncode == 0


def test_freeze_root_and_live_child(example):
    p = example
    p.sm("new", "base")
    p.append("config/base.yaml", "stats:\n  top_n: 2\n")
    p.commit()
    p.sm("derive", "base", "child")
    p.commit()
    before = p.sm("show-config", "child", "--plain").stdout
    out = p.sm("freeze", "base").stdout
    assert "from config/defaults.yaml" in out and "Live children (child)" in out
    assert yamlio.load(p.root / "config/base.yaml")["frozen_from"] is None
    assert not (p.root / "workflow/rules/base.smk").exists()  # nothing to copy
    p.commit()
    # the child's effective configuration is unchanged, but defaults no longer reach it
    assert p.sm("show-config", "child", "--plain").stdout == before
    p.write("config/defaults.yaml", p.read("config/defaults.yaml").replace("min_length: 1", "min_length: 9"))
    p.commit()
    assert p.sm("show-config", "child", "--plain").stdout == before
    p.snakemake("child")
    assert p.sm("check").returncode == 0


def test_freeze_preconditions(example):
    p = example
    par_kid(p)
    p.append("workflow/rules/par.smk", "# uncommitted\n")
    r = p.sm("freeze", "kid", check=False)
    assert r.returncode == 2 and "uncommitted changes" in r.stderr and "workflow/rules/par.smk" in r.stderr
    p.git("checkout", "--", "workflow/rules/par.smk")
    p.append("config/kid.yaml", "stats:\n  top_n: zero\n")
    p.commit()
    r = p.sm("freeze", "kid", check=False)
    assert r.returncode == 2 and "invalid /stats/top_n" in r.stderr
    p.git("checkout", "HEAD~1", "--", "config/kid.yaml")
    p.commit()
    (p.root / "results/kid/.snakemake/locks").mkdir(parents=True)
    (p.root / "results/kid/.snakemake/locks/0.input.lock").write_text("x")
    r = p.sm("freeze", "kid", check=False)
    assert r.returncode == 2 and "snakemake --unlock" in r.stderr
    assert tree_state(p) == ("", [], [])


POINTS = ["before-apply", "after-write:config/kid.yaml", "after-write:workflow/rules/kid.smk", "before-move"]


@pytest.mark.parametrize("point", POINTS)
def test_freeze_fault_rolls_back(example, point):
    p = example
    par_kid(p)
    r = p.sm("freeze", "kid", check=False, extra_env={"SNAKEMOLT_FAULT_AT": point})
    assert r.returncode != 0 and "injected fault" in r.stderr
    assert tree_state(p) == ("", [], [])


@pytest.mark.parametrize("point", POINTS)
def test_freeze_crash_is_recovered(example, point):
    p = example
    par_kid(p)
    r = p.sm("freeze", "kid", check=False,
             extra_env={"SNAKEMOLT_FAULT_AT": point, "SNAKEMOLT_FAULT_MODE": "crash"})
    assert r.returncode == 99
    r = p.sm("freeze", "kid")
    assert "rolled back the unfinished operation 'freeze kid'" in r.stderr
    assert yamlio.load(p.root / "config/kid.yaml")["frozen_from"] == "par"
    status, leftovers, pending = tree_state(p)
    assert leftovers == [] and pending == []
    assert sorted(l[3:] for l in status.splitlines()) == [
        "config/kid.yaml", "config/lineage/kid.yaml", "workflow/rules/kid.smk"]


def test_freeze_fault_after_done_keeps_change(example):
    p = example
    par_kid(p)
    r = p.sm("freeze", "kid", check=False, extra_env={"SNAKEMOLT_FAULT_AT": "after-done"})
    assert r.returncode != 0
    assert yamlio.load(p.root / "config/kid.yaml")["frozen_from"] == "par"
    assert tree_state(p)[1:] == ([], [])


def test_derive_crash_is_recovered(example):
    p = example
    p.sm("new", "a")
    p.commit()
    r = p.sm("derive", "a", "b", check=False,
             extra_env={"SNAKEMOLT_FAULT_AT": "after-move:b", "SNAKEMOLT_FAULT_MODE": "crash"})
    assert r.returncode == 99
    assert (p.root / "results/b").exists()
    p.sm("new", "c")  # any lifecycle command recovers first
    assert not (p.root / "results/b").exists() and not (p.root / "config/b.yaml").exists()
    assert (p.root / "results/c").is_dir()


# --- check -----------------------------------------------------------------------------


def lines(r):
    return (r.stdout + r.stderr).splitlines()


def test_check_finds_schema_drift_in_frozen_snapshot(example):
    p = example
    par_kid(p)
    p.sm("freeze", "kid")
    p.commit()
    schema = "workflow/modules/stats/workflow/schemas/config.schema.yaml"
    p.write(schema, p.read(schema).replace(
        "      top_n: {type: integer, minimum: 1}\n    required: [top_n]",
        "      top_n: {type: integer, minimum: 1}\n      min_count: {type: integer}\n    required: [top_n, min_count]"))
    p.write("config/defaults.yaml", p.read("config/defaults.yaml").replace("top_n: 5", "top_n: 5\n  min_count: 2"))
    p.commit()
    r = p.sm("check", check=False)
    assert r.returncode == 1
    assert "error: analysis kid: missing /stats/min_count (defaults.yaml: 2)" in lines(r)
    assert not any("analysis par" in l for l in lines(r))
    # the run stops at load with the same message
    r = p.snakemake("kid", "-n", check=False)
    assert r.returncode != 0 and "missing /stats/min_count (defaults.yaml: 2)" in r.stdout + r.stderr


def test_check_finds_inconsistencies(example):
    p = example
    p.sm("new", "a")
    p.sm("new", "other")
    p.commit()
    p.sm("derive", "a", "b")
    p.commit()
    assert p.sm("check").returncode == 0

    p.write("config/b.yaml", "parent: other\n")  # re-parented by hand
    p.write("config/defaults.yaml", re.sub(r"stats:.*\n  top_n:.*\n", "stats: {}\n", p.read("config/defaults.yaml")))
    p.write("environment.yaml", p.read("environment.yaml").replace("snakemake-minimal ==", "snakemake-minimal ==0.0.0#"))
    p.write("workflow/rules/a.smk", "# >>> snakemolt: copied from workflow/rules/x.smk\n")
    os.remove(p.root / "results/a/config.yaml")
    os.symlink("../../config/other.yaml", p.root / "results/a/config.yaml")
    (p.root / "results/ghost").mkdir()
    os.symlink("../../workflow", p.root / "results/ghost/workflow")
    r = p.sm("check", check=False)
    out = lines(r)
    assert r.returncode == 1
    assert any(l.startswith("error: analysis b: has parent 'other', but config/lineage/b.yaml says it was derived from 'a'") for l in out)
    assert "error: config/defaults.yaml: missing /stats/top_n" in out
    assert any(l.startswith("error: environment.yaml: pins snakemake 0.0.0") for l in out)
    assert "error: workflow/rules/a.smk: 1 copied-block start(s) but 0 end(s)." in out
    assert "error: results/a/config.yaml: should be a link to ../../config/a.yaml." in out
    assert any(l.startswith("warning: results/ghost: is a working directory of no analysis") for l in out)


def test_check_warnings_do_not_fail(example):
    p = example
    p.sm("new", "a")
    p.write("config/hand.yaml", "parent: a\n")  # a child written by hand: no lineage
    p.commit()
    r = p.sm("check")
    assert r.returncode == 0
    assert any(l.startswith("warning: analysis hand: has parent a but no config/lineage/hand.yaml") for l in lines(r))


def test_override_in_a_frozen_analysis_extends_the_copied_version(example):
    p = example
    p.sm("new", "p")
    p.commit()
    p.sm("override", "p", "count_words")
    p.commit()
    p.sm("derive", "p", "k")
    p.commit()
    p.sm("freeze", "k")
    p.commit()
    out = p.sm("override", "k", "count_words").stdout
    assert "use rule count_words_p as count_words_k with:" in out
    assert p.sm("override", "k", "count_words", check=False).returncode == 2  # now k owns one


def test_tree_shows_a_cycle_made_by_a_reused_name(example):
    p = example
    for cmd in (("new", "a"), ("derive", "a", "b"), ("freeze", "b"), ("delete", "a", "--workdir"),
                ("derive", "b", "a")):
        p.sm(*cmd)
        p.commit()
    lines = p.sm("tree").stdout.splitlines()
    assert lines[0].startswith("b  [lineage cycle") and lines[1].startswith("└── a")


def test_init_skips_finder_files(init_project):
    p = init_project()
    assert list(p.root.rglob(".DS_Store")) == []


def test_freeze_refuses_an_uncommitted_deletion(example):
    p = example
    p.sm("new", "p")
    p.commit()
    p.sm("derive", "p", "k")
    p.commit()
    (p.root / "config/lineage/k.yaml").unlink()
    r = p.sm("freeze", "k", check=False)
    assert r.returncode == 2 and "config/lineage/k.yaml" in r.stderr


def test_freeze_keeps_an_override_below_copied_versions_without_a_blank_line(example):
    p = example
    p.sm("new", "p")
    p.commit()
    p.sm("override", "p", "stats_top_words")
    p.append("workflow/rules/p.smk", "    params:\n        n=3\n")
    p.commit()
    p.sm("derive", "p", "k")
    p.write("workflow/rules/k.smk", "#: @module: Child\nuse rule stats_top_words_p as stats_top_words_k with:\n"
            "    params:\n        n=2\n")
    p.commit()
    p.sm("freeze", "k")
    text = p.read("workflow/rules/k.smk")
    assert text.index("use rule stats_top_words as stats_top_words_p") < text.index("as stats_top_words_k")
    p.commit()
    p.snakemake("k")
    assert len(p.read("results/k/results/stats/top_words.tsv").splitlines()) == 3


@pytest.mark.parametrize("command", [["derive", "k", "g"], ["freeze", "k"], ["override", "g2", "count_words"]])
def test_uncommitted_deletion_of_a_rule_file_is_refused(example, command):
    p = example
    p.sm("new", "p")
    p.commit()
    p.sm("derive", "p", "k")
    p.write("workflow/rules/k.smk", '#: @module: k\n\n#: @summary: x\nrule extra_k:\n'
            '    output: "results/extra.txt"\n    shell: "echo k > {output}"\n')
    p.commit()
    p.sm("derive", "k", "g2")
    p.commit()
    (p.root / "workflow/rules/k.smk").unlink()
    r = p.sm(*command, check=False)
    assert r.returncode == 2 and "workflow/rules/k.smk" in r.stderr


def supersedes_family(p):
    """kid replaces gp's version of stats_top_words, with @supersedes right below @module."""
    p.sm("new", "gp")
    p.commit()
    p.sm("override", "gp", "stats_top_words")
    p.append("workflow/rules/gp.smk", "    params:\n        n=3\n")
    p.commit()
    p.sm("derive", "gp", "par")
    p.commit()
    p.sm("derive", "par", "kid")
    p.write("workflow/rules/kid.smk", "#: @module: kid\n#: @supersedes: stats_top_words_gp\n"
            "use rule stats_top_words as stats_top_words_kid with:\n    params:\n        n=1\n")
    p.commit()
    p.snakemake("kid", "-n")


def test_freeze_keeps_supersedes_right_below_the_module_comment(example):
    p = example
    supersedes_family(p)
    p.sm("freeze", "kid")
    p.commit()
    p.sm("check")
    p.snakemake("kid")
    assert len(p.read("results/kid/results/stats/top_words.tsv").splitlines()) == 2


def test_promote_keeps_supersedes_right_below_the_module_comment(example):
    p = example
    supersedes_family(p)
    p.sm("promote", "kid")
    assert "#: @supersedes: stats_top_words_gp\nuse rule stats_top_words as stats_top_words_par" in p.read(
        "workflow/rules/par.smk")
    p.commit()
    p.sm("check")


def old_split(text):
    """The split of 8cae2ec: every comment line above the first statement went to the header."""
    head, _, rest = text.partition("use rule")
    return head, "use rule" + rest


def test_freeze_refuses_to_write_a_rule_file_it_breaks(example, monkeypatch):
    from snakemolt import lifecycle, overrides
    from snakemolt.errors import SnakemoltError
    from snakemolt.project import Project

    p = example
    supersedes_family(p)
    before = p.read("workflow/rules/kid.smk")
    monkeypatch.setattr(overrides, "_split_header", old_split)
    with pytest.raises(SnakemoltError, match="would leave workflow/rules/kid.smk unusable"):
        lifecycle.freeze(Project(p.root), "kid")
    assert p.read("workflow/rules/kid.smk") == before


def test_promote_blocks_a_parent_rule_file_it_breaks(example, monkeypatch):
    from snakemolt import overrides, promote
    from snakemolt.project import Project

    p = example
    supersedes_family(p)
    monkeypatch.setattr(overrides, "_split_header", old_split)
    monkeypatch.setattr(promote, "freeze_changes", lambda *a: type("F", (), {"writes": {}, "event": {}, "stats": {}})())
    plan = promote.make_plan(Project(p.root), "kid")
    assert any(b.startswith("par's rule file after promotion: Competing overrides") for b in plan.blocked)


def test_backup_fault_leaves_original_untouched(example):
    p = example
    p.sm("new", "par")
    p.commit()
    p.sm("derive", "par", "kid")
    p.append("config/kid.yaml", "stats: {top_n: 2}\n")
    p.commit()
    orig = p.read("config/kid.yaml")
    # Simulate an interrupted backup (exception and hard crash); rollback must never clobber original
    r = p.sm("freeze", "kid", check=False, extra_env={"SNAKEMOLT_FAULT_AT": "during-backup"})
    assert r.returncode != 0 and p.read("config/kid.yaml") == orig
    r = p.sm("freeze", "kid", check=False,
             extra_env={"SNAKEMOLT_FAULT_AT": "during-backup", "SNAKEMOLT_FAULT_MODE": "crash"})
    assert r.returncode == 99 and p.read("config/kid.yaml") == orig
    # Corrupt any leftover backup file in the crashed journal to prove recovery never restores from 'preparing'
    for bf in (p.root / ".snakemolt/journal").rglob("kid.yaml*"):
        bf.write_text("# TRUNC")
    out = p.sm("freeze", "kid")
    assert "rolled back the unfinished operation 'freeze kid'" in out.stderr
    assert "frozen_from: par" in p.read("config/kid.yaml")
    assert "# TRUNC" not in p.read("config/kid.yaml")


def test_regular_file_at_modifications_smk_preserved(example):
    p = example
    p.sm("new", "par")
    p.commit()
    p.sm("derive", "par", "kid")
    p.commit()
    # Place regular files where modifications.smk symlinks would be created
    p.write("results/kid/modifications.smk", "# custom user note\n")
    p.write("results/par/modifications.smk", "# par note\n")
    out_ov = p.sm("override", "kid", "stats_top_words").stdout
    assert "not a symlink; kept it as is" in out_ov
    assert p.read("results/kid/modifications.smk") == "# custom user note\n"
    p.append("workflow/rules/kid.smk", "    params:\n        n=2\n")
    p.commit()
    out_pr = p.sm("promote", "kid").stdout
    assert "results/par/modifications.smk already exists and is not a symlink" in out_pr
    assert p.read("results/par/modifications.smk") == "# par note\n"
    assert p.read("results/kid/modifications.smk") == "# custom user note\n"


@pytest.mark.parametrize("flag", ["--assume-unchanged", "--skip-worktree"])
def test_freeze_refuses_clean_flagged_config_and_succeeds_when_cleared(example, tmp_path, flag):
    import subprocess

    from .conftest import Proj

    p = example
    p.sm("new", "base")
    p.commit()
    p.git("update-index", flag, "config/base.yaml")
    r = p.sm("freeze", "base", check=False)
    assert r.returncode == 2 and "Git index flags" in r.stderr and "config/base.yaml" in r.stderr
    # Clear flag, freeze, commit, and verify frozen state survives in a clone
    p.git("update-index", flag.replace("--", "--no-"), "config/base.yaml")
    p.sm("freeze", "base")
    p.git("add", "config/base.yaml", "config/lineage/base.yaml")
    p.git("commit", "-qm", "Freeze base")
    clone = tmp_path / "clone"
    subprocess.run(["git", "clone", "-q", str(p.root), str(clone)], check=True)
    q = Proj(clone)
    assert "frozen root" in q.sm("show-config", "base").stdout
    assert q.sm("check").returncode == 0


def test_failed_transaction_preserves_committed_symlink(example):
    import os

    p = example
    p.sm("new", "base")
    (p.root / "defs").mkdir()
    (p.root / "config/base.yaml").rename(p.root / "defs/base.yaml")
    os.symlink("../defs/base.yaml", p.root / "config/base.yaml")
    p.commit()
    # Both exception rollback and crash recovery must preserve the symlink verbatim
    r = p.sm("freeze", "base", check=False, extra_env={"SNAKEMOLT_FAULT_AT": "before-apply"})
    assert r.returncode != 0
    assert (p.root / "config/base.yaml").is_symlink()
    assert os.readlink(p.root / "config/base.yaml") == "../defs/base.yaml"
    assert p.git("status", "--porcelain") == ""

    r = p.sm("freeze", "base", check=False,
             extra_env={"SNAKEMOLT_FAULT_AT": "before-apply", "SNAKEMOLT_FAULT_MODE": "crash"})
    assert r.returncode == 99
    # Next lifecycle command triggers recovery; ensure symlink is still intact before its own write fails
    p.sm("restore")
    assert (p.root / "config/base.yaml").is_symlink()
    assert os.readlink(p.root / "config/base.yaml") == "../defs/base.yaml"
    assert p.git("status", "--porcelain") == ""


def test_check_reports_broken_rule_symlink_once_and_handles_bad_ref_and_defaults_key(example):
    import os

    p = example
    p.sm("new", "base")
    p.commit()
    os.symlink("missing.smk", p.root / "workflow/rules/base.smk")
    r = p.sm("check", check=False)
    broken_lines = [l for l in (r.stdout + r.stderr).splitlines() if "broken symlink" in l]
    assert r.returncode == 1 and len(broken_lines) == 1
    (p.root / "workflow/rules/base.smk").unlink()

    p.append(
        "workflow/schemas/config.schema.yaml",
        "\nallOf:\n  - properties:\n      samples: {$ref: '#/$defs/absent'}\n",
    )
    r_ref = p.sm("check", check=False)
    assert r_ref.returncode == 1 and "Traceback" not in r_ref.stderr and "unresolved $ref" in r_ref.stdout + r_ref.stderr

    p.git("checkout", "--", "workflow/schemas/config.schema.yaml")
    p.append("config/defaults.yaml", "\nmodes:\n  1: bad\n")
    r_def = p.sm("check", check=False)
    assert r_def.returncode == 1 and "must be a string" in r_def.stdout + r_def.stderr


def test_check_shared_broken_link_even_if_parent_invalid(example):
    p = example
    p.sm("new", "base")
    p.commit()
    p.sm("derive", "base", "kid")
    (p.root / "workflow/rules/base.smk").symlink_to("missing.smk")
    for invalid in (False, True):
        if invalid:
            p.append("config/base.yaml", "modes: {1: bad}\n")
        result = p.sm("check", check=False)
        text = result.stdout + result.stderr
        assert result.returncode == 1 and text.count("broken symlink") == 1
        assert "workflow/rules/base.smk" in text
        if invalid:
            assert "mapping key" in text and "names parent 'base'" not in text
