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


def transaction_state(project):
    status = project.git("status", "--porcelain")
    leftovers = sorted(entry.name for entry in (project.root / "results").glob(".snakemolt-*"))
    journal_dir = project.root / ".snakemolt/journal"
    return status, leftovers, sorted(entry.name for entry in journal_dir.iterdir()) if journal_dir.is_dir() else []


def create_analysis_family(project, sibling_override=False):
    project.snakemolt("new", "par")
    project.commit()
    project.snakemolt("derive", "par", "kid")
    project.snakemolt("derive", "par", "sib")
    project.commit()
    project.append("config/kid.yaml", "stats:\n  top_n: 2\n")
    project.snakemolt("override", "kid", "stats_top_words")
    project.append("workflow/rules/kid.smk", "    params:\n        n=1\n")
    if sibling_override:
        project.snakemolt("override", "sib", "stats_top_words")
        project.append("workflow/rules/sib.smk", "    params:\n        n=4\n")
    project.commit()


def test_promote_moves_keys_and_rules_and_freezes_child(example):
    project = example
    create_analysis_family(project)
    project.snakemake("kid")
    project.snakemake("par")
    promotion_output = project.snakemolt("promote", "kid").stdout
    assert "Promoted kid into par; kid is now frozen." in promotion_output
    assert (
        "/stats/top_n: 5 -> 2" in promotion_output
        and "stats_top_words_kid -> stats_top_words_par" in promotion_output
    )
    assert "sib: /stats/top_n 5 -> 2; rule stats_top_words uses stats_top_words_par" in promotion_output
    project.commit()

    parent_config = yamlio.load(project.root / "config/par.yaml")
    assert parent_config == {"stats": {"top_n": 2}}
    assert "# Analysis par" in project.read("config/par.yaml")  # comments kept
    rules = project.read("workflow/rules/par.smk")
    assert "use rule stats_top_words as stats_top_words_par with:" in rules and "_kid" not in rules
    child_config = yamlio.load(project.root / "config/kid.yaml")
    assert child_config["frozen_from"] == "par" and child_config["stats"] == {"top_n": 2}
    assert "use rule stats_top_words as stats_top_words_kid" in project.read("workflow/rules/kid.smk")
    parent_event = yamlio.load(project.root / "config/lineage/par.yaml")["events"][-1]
    child_event = yamlio.load(project.root / "config/lineage/kid.yaml")["events"][-1]
    assert (
        parent_event["type"] == "promoted_into"
        and parent_event["from"] == "kid"
        and parent_event["keys"] == ["/stats/top_n"]
    )
    assert child_event["type"] == "promote" and child_event["into"] == "par" and child_event["frozen_from"] == "par"
    assert (project.root / "results/par/modifications.smk").is_symlink()

    assert "Nothing to be done" in project.snakemake("kid", "-n").stdout
    assert scheduled_rules(project.snakemake("par", "-n")) == ["all", "stats_top_words_par"]
    project.snakemake("par")
    assert project.read("results/par/results/stats/top_words.tsv") == project.read(
        "results/kid/results/stats/top_words.tsv"
    )
    assert project.snakemolt("check").returncode == 0


def test_three_way_conflicts(example):
    project = example
    project.snakemolt("new", "par")
    project.commit()
    project.snakemolt("derive", "par", "kid")
    project.commit()
    # kid: changes min_length and top_n, and pins samples to the value par had then
    project.append("config/kid.yaml", "count:\n  min_length: 4\nstats:\n  top_n: 2\nsamples: [s1, s2, s3]\n")
    # par, later: also changes min_length, and drops a sample
    project.append("config/par.yaml", "count:\n  min_length: 3\nsamples: [s1, s2]\n")
    project.commit()
    command_result = project.snakemolt("promote", "kid", check=False)
    assert command_result.returncode == 2
    error_message = command_result.stderr
    assert "/count/min_length: baseline 1, par now 3, kid 4" in error_message
    assert "/samples: par keeps [\"s1\", \"s2\"]" in error_message
    assert "--accept-conflicts" in error_message
    assert transaction_state(project) == ("", [], [])

    promotion_output = project.snakemolt("promote", "kid", "--accept-conflicts").stdout
    assert "kid's value is taken" in promotion_output
    parent_config = yamlio.load(project.root / "config/par.yaml")
    assert parent_config == {"count": {"min_length": 4}, "samples": ["s1", "s2"], "stats": {"top_n": 2}}
    promotion_event = yamlio.load(project.root / "config/lineage/par.yaml")["events"][-1]
    assert promotion_event["accepted_conflicts"] == ["/count/min_length"]


def test_preview_changes_nothing_and_sibling_conflict_blocks(example):
    project = example
    create_analysis_family(project, sibling_override=True)
    promotion_output = project.snakemolt("promote", "kid", "--preview").stdout
    assert "preview: nothing was changed" in promotion_output
    assert "sib: Competing overrides of rule 'stats_top_words'" in promotion_output
    assert transaction_state(project) == ("", [], [])
    command_result = project.snakemolt("promote", "kid", check=False)
    assert command_result.returncode == 2 and "blocks the promotion" in command_result.stderr
    assert transaction_state(project) == ("", [], [])
    promotion_output = project.snakemolt("promote", "kid", "--accept-conflicts").stdout
    assert "they will stop at load until fixed" in promotion_output
    project.commit()
    command_result = project.snakemake("sib", "-n", check=False)
    assert command_result.returncode != 0 and "Competing overrides" in command_result.stdout + command_result.stderr


def test_childs_own_children_are_unaffected(example):
    project = example
    create_analysis_family(project)
    project.snakemolt("derive", "kid", "grandkid")
    project.append("config/grandkid.yaml", "count:\n  min_length: 2\n")
    project.commit()
    values = lambda: [
        line
        for line in project.snakemolt("show-config", "grandkid", "--plain").stdout.splitlines()
        if not line.startswith("#")
    ]  # noqa: E731
    before = values()
    promotion_output = project.snakemolt("promote", "kid").stdout
    assert "grandkid" in promotion_output and "now start from kid's snapshot" in promotion_output
    assert "grandkid:" not in promotion_output.split("Other live analyses that change:")[-1].split("To see")[0]
    project.commit()
    assert values() == before
    assert "chain: kid > grandkid" in project.snakemolt("show-config", "grandkid").stdout
    assert "stats_top_words_kid" in scheduled_rules(project.snakemake("grandkid", "-n", "--forceall"))


def test_refusals(example):
    project = example
    create_analysis_family(project)
    cases = [
        ("par", "has no parent"),
    ]
    for name, message in cases:
        command_result = project.snakemolt("promote", name, check=False)
        assert command_result.returncode == 2 and message in command_result.stderr, command_result.stderr
    # a child written by hand has no baseline
    project.write("config/hand.yaml", "parent: par\nstats:\n  top_n: 3\n")
    project.commit()
    command_result = project.snakemolt("promote", "hand", check=False)
    assert command_result.returncode == 2 and "no derivation baseline" in command_result.stderr
    # nothing to move
    project.snakemolt("derive", "par", "same")
    project.commit()
    command_result = project.snakemolt("promote", "same", check=False)
    assert (
        command_result.returncode == 2
        and "Nothing to promote" in command_result.stderr
        and "snakemolt freeze same" in command_result.stderr
    )
    # an override that extends the parent's own version needs a manual merge (version 1)
    project.snakemolt("override", "par", "count_words")
    project.append("workflow/rules/par.smk", "    params:\n        x=1\n")
    project.commit()
    project.snakemolt("override", "kid", "count_words")
    project.commit()
    command_result = project.snakemolt("promote", "kid", check=False)
    assert (
        command_result.returncode == 2
        and "extends par's 'count_words_par'" in command_result.stderr
        and "by hand" in command_result.stderr
    )
    project.git("reset", "--hard", "HEAD~1")
    # uncommitted parent file, lock in a sibling, frozen child, frozen parent
    project.append("config/par.yaml", "# edit\n")
    command_result = project.snakemolt("promote", "kid", check=False)
    assert (
        command_result.returncode == 2
        and "uncommitted changes" in command_result.stderr
        and "config/par.yaml" in command_result.stderr
    )
    project.git("checkout", "--", "config/par.yaml")
    lock = project.root / "results/sib/.snakemake/locks"
    lock.mkdir(parents=True)
    (lock / "0.input.lock").write_text("x")
    command_result = project.snakemolt("promote", "kid", check=False)
    assert (
        command_result.returncode == 2
        and "results/sib" in command_result.stderr
        and "snakemake --unlock" in command_result.stderr
    )
    (lock / "0.input.lock").unlink()
    project.snakemolt("freeze", "sib")
    project.commit()
    command_result = project.snakemolt("promote", "sib", check=False)
    assert command_result.returncode == 2 and "sib is frozen" in command_result.stderr
    project.snakemolt("freeze", "par")
    project.commit()
    command_result = project.snakemolt("promote", "kid", check=False)
    assert command_result.returncode == 2 and "parent par is frozen" in command_result.stderr
    assert transaction_state(project)[0] == ""


@pytest.mark.parametrize("point", ["before-apply", "after-write:config/par.yaml", "after-write:workflow/rules/par.smk"])
def test_fault_rolls_back_both(example, point):
    project = example
    create_analysis_family(project)
    command_result = project.snakemolt("promote", "kid", check=False, extra_env={"SNAKEMOLT_FAULT_AT": point})
    assert command_result.returncode != 0 and "injected fault" in command_result.stderr
    assert transaction_state(project) == ("", [], [])
    command_result = project.snakemolt(
        "promote",
        "kid",
        check=False,
        extra_env={"SNAKEMOLT_FAULT_AT": point, "SNAKEMOLT_FAULT_MODE": "crash"},
    )
    assert command_result.returncode == 99
    promotion_output = project.snakemolt("promote", "kid")
    assert "rolled back the unfinished operation 'promote kid'" in promotion_output.stderr
    assert yamlio.load(project.root / "config/kid.yaml")["frozen_from"] == "par"


def test_promote_keeps_literals_and_renames_rule_references(example):
    project = example
    project.snakemolt("new", "par")
    project.commit()
    project.snakemolt("derive", "par", "kid")
    project.append("config/kid.yaml", "snakemolt: {targets: [results/note_kid.txt]}\n")
    project.write(
        "workflow/rules/kid.smk",
        '''
rule make_kid:
    output: "results/make_kid.txt"
    shell: "echo make_kid > {output}"

# note_kid is a file label
rule note_kid:
    input: rules.make_kid.output
    output: "results/note_kid.txt"
    shell:
        """cat {input} > {output}
        echo note_kid >> {output}"""
''',
    )
    project.commit()
    project.snakemake("kid")
    project.snakemolt("promote", "kid")
    project.commit()
    text = project.read("workflow/rules/par.smk")
    assert "rule note_par:" in text and "rules.make_par.output" in text
    assert "# note_kid is a file label" in text
    project.snakemake("par")
    assert project.read("results/par/results/note_kid.txt") == project.read("results/kid/results/note_kid.txt")


def test_rule_right_below_the_module_comment_is_promoted(example):
    # With no blank line after '#: @module:', the whole file was taken as its header and dropped.
    project = example
    project.snakemolt("new", "par")
    project.commit()
    project.snakemolt("derive", "par", "kid")
    project.append("config/kid.yaml", "snakemolt: {targets: [results/extra.txt]}\n")
    project.write(
        "workflow/rules/kid.smk",
        '#: @module: Child\nrule extra_kid:\n    output: "results/extra.txt"\n    shell: "echo hi > {output}"\n',
    )
    project.commit()
    project.snakemolt("promote", "kid")
    assert "rule extra_par:" in project.read("workflow/rules/par.smk")
    project.commit()
    project.snakemolt("check")
    assert "extra_par" in scheduled_rules(project.snakemake("par", "-n"))


def test_promote_blocks_when_a_renamed_rule_would_not_reach_the_parent(example, monkeypatch):
    from snakemolt import overrides, promote
    from snakemolt.project import Project

    project = example
    project.snakemolt("new", "par")
    project.commit()
    project.snakemolt("derive", "par", "kid")
    project.write(
        "workflow/rules/kid.smk",
        '#: @module: Child\n\nrule extra_kid:\n    output: "results/extra.txt"\n    shell: "echo hi > {output}"\n',
    )
    project.commit()
    monkeypatch.setattr(overrides, "_split_header", lambda text: (text, ""))  # loses every rule
    plan = promote.make_plan(Project(project.root), "kid")
    assert any("would not reach par's rule file: extra_kid -> extra_par" in blocker for blocker in plan.blocked)


def test_promote_blocks_when_descendant_fails_schema(example):
    project = example
    project.append(
        "workflow/schemas/config.schema.yaml",
        "\nif:\n"
        "  properties:\n"
        "    count:\n"
        "      properties:\n"
        "        min_length: {minimum: 4}\n"
        "      required: [min_length]\n"
        "  required: [count]\n"
        "then:\n"
        "  properties:\n"
        "    stats:\n"
        "      properties:\n"
        "        top_n: {maximum: 3}\n"
        "      required: [top_n]\n"
        "  required: [stats]\n",
    )
    project.snakemolt("new", "par")
    project.commit()
    project.snakemolt("derive", "par", "kid")
    project.snakemolt("derive", "par", "sib")
    project.append("config/kid.yaml", "count: {min_length: 4}\nstats: {top_n: 2}\n")
    project.append("config/sib.yaml", "stats: {top_n: 10}\n")  # valid while par has min_length: 1
    project.commit()
    preview = project.snakemolt("promote", "kid", "--preview").stdout
    assert "sib's configuration would not validate" in preview
    command_result = project.snakemolt("promote", "kid", "--accept-conflicts", check=False)
    assert command_result.returncode == 2 and "sib's configuration would not validate" in command_result.stderr
    assert transaction_state(project) == ("", [], [])


def test_promote_preview_shows_blockers_instead_of_crashing_on_freeze_error(example):
    project = example
    project.snakemolt("new", "par")
    project.commit()
    project.snakemolt("derive", "par", "kid")
    project.snakemolt("override", "kid", "count_words")
    project.snakemolt("override", "par", "count_words")
    project.commit()
    command_result = project.snakemolt("promote", "kid", "--preview")
    assert "Cannot promote:" in command_result.stdout and "preview: nothing was changed" in command_result.stdout


@pytest.mark.parametrize("receiver", ["par", "root"])
@pytest.mark.parametrize("value", [1, 4])
def test_full_promotion_compares_with_the_last_selective_promotion(example, receiver, value):
    """After kid sent min_length 2 up, both going back to 1 and on to 4 are kid's change, not par's."""
    project = example
    project.snakemolt("new", "root")
    project.commit()
    project.snakemolt("derive", "root", "par")
    project.commit()
    project.snakemolt("derive", "par", "kid")
    project.append("config/kid.yaml", "count: {min_length: 2}\n")
    project.commit("kid correction")
    project.snakemolt("promote", "kid", "--to", receiver, "--config", "/count/min_length")
    project.append("config/kid.yaml", f"count: {{min_length: {value}}}\nstats: {{top_n: 2}}\n")
    project.commit("kid changes its mind")
    promotion_output = project.snakemolt("promote", "kid").stdout
    assert f"/count/min_length: 2 -> {value}" in promotion_output
    assert "Not moved" not in promotion_output and "Conflicts" not in promotion_output
    parent_config = yamlio.load(project.root / "config/par.yaml")
    assert parent_config["count"] == {"min_length": value} and parent_config["stats"] == {"top_n": 2}


def test_full_promotion_still_sees_a_parent_change_after_a_selective_promotion(example):
    project = example
    project.snakemolt("new", "par")
    project.commit()
    project.snakemolt("derive", "par", "kid")
    project.append("config/kid.yaml", "count: {min_length: 2}\n")
    project.commit("kid correction")
    project.snakemolt("promote", "kid", "--config", "/count/min_length")
    project.commit("promoted")
    project.write("config/par.yaml", "count: {min_length: 3}\n")
    project.append("config/kid.yaml", "count: {min_length: 1}\n")
    project.commit("both change it")
    command_result = project.snakemolt("promote", "kid", check=False)
    assert command_result.returncode == 2
    assert "/count/min_length: baseline 2, par now 3, kid 1" in command_result.stderr


def add_override_with_constant(project, analysis, rule, minimum):
    """Override ``rule`` with a parameter that reads MIN only when the job is planned."""
    project.snakemolt("override", analysis, rule)
    path = f"workflow/rules/{analysis}.smk"
    header, separator, stub = project.read(path).partition("use rule")
    project.write(
        path, f"{header}{minimum}\n\n{separator}{stub}    params:\n        min_length=lambda wildcards: MIN\n"
    )


def counting_minimum(project, analysis):
    planned = project.snakemake(analysis, "-n", "-p", "-F").stdout
    return planned.partition("awk -v m=")[2].split()[0]


@pytest.mark.parametrize("defined_in", ["parent", "shared"])
def test_promote_refuses_to_redefine_a_name_that_existing_rules_read(example, defined_in):
    project = example
    project.snakemolt("new", "par")
    if defined_in == "parent":
        add_override_with_constant(project, "par", "count_words", "MIN = 2")
        path = "workflow/rules/par.smk"
    else:
        path = "workflow/rules/count.smk"
        project.write(path, "MIN = 2\n" + project.read(path).replace(
            'min_length=config["count"]["min_length"]', "min_length=lambda wildcards: MIN"))
    project.commit()
    project.snakemolt("derive", "par", "kid")
    project.commit()
    add_override_with_constant(project, "kid", "stats_top_words", "MIN = 9")
    project.commit()
    # the child already runs the inherited rule with its own value: 'check' says so
    assert (counting_minimum(project, "par"), counting_minimum(project, "kid")) == ("2", "9")
    check_result = project.snakemolt("check")
    warnings = [line for line in (check_result.stdout + check_result.stderr).splitlines() if "MIN" in line]
    assert len(warnings) == 1 and "workflow/rules/kid.smk" in warnings[0] and path in warnings[0]

    clash = f"workflow/rules/kid.smk defines 'MIN' differently than {path}"
    assert clash in project.snakemolt("promote", "kid", "--preview").stdout
    refused = project.snakemolt("promote", "kid", check=False)
    assert refused.returncode == 2 and clash in refused.stdout + refused.stderr
    assert transaction_state(project) == ("", [], [])

    project.write("workflow/rules/kid.smk", project.read("workflow/rules/kid.smk").replace("MIN", "MIN_KID"))
    project.commit()
    assert "MIN" not in project.snakemolt("check").stdout
    project.snakemolt("promote", "kid")
    assert counting_minimum(project, "par") == "2"


def test_promote_accepts_a_name_with_the_same_definition(example):
    project = example
    project.snakemolt("new", "par")
    add_override_with_constant(project, "par", "count_words", "from pathlib import Path\nMIN = 2")
    project.commit()
    project.snakemolt("derive", "par", "kid")
    project.commit()
    add_override_with_constant(project, "kid", "stats_top_words", "from pathlib import Path, PurePath\nMIN = 2")
    project.commit()
    assert "MIN" not in project.snakemolt("check").stdout
    project.snakemolt("promote", "kid")
    assert counting_minimum(project, "par") == "2"


def test_promote_refuses_a_name_that_a_sibling_defines_differently(example):
    project = example
    project.snakemolt("new", "par")
    project.commit()
    for name in ("kid", "sib"):
        project.snakemolt("derive", "par", name)
    project.commit()
    add_override_with_constant(project, "kid", "count_words", "MIN = 9")
    add_override_with_constant(project, "sib", "stats_top_words", "MIN = 4")
    project.commit()
    assert "MIN" not in project.snakemolt("check").stdout  # neither includes the other's file
    # sib would inherit kid's rule but run it with its own MIN
    refused = project.snakemolt("promote", "kid", check=False)
    assert refused.returncode == 2
    assert "workflow/rules/sib.smk defines 'MIN' differently than workflow/rules/kid.smk" in refused.stderr
    assert transaction_state(project) == ("", [], [])
