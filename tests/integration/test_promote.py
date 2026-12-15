import pytest

from snakemolt import yamlio

pytestmark = pytest.mark.integration


def jobs(r):
    return sorted({l.split()[1].rstrip(":") for l in (r.stdout + r.stderr).splitlines() if l.startswith("rule ")})


def state(p):
    status = p.git("status", "--porcelain")
    leftovers = sorted(x.name for x in (p.root / "results").glob(".snakemolt-*"))
    j = p.root / ".snakemolt/journal"
    return status, leftovers, sorted(x.name for x in j.iterdir()) if j.is_dir() else []


def family(p, sibling_override=False):
    p.sm("new", "par")
    p.commit()
    p.sm("derive", "par", "kid")
    p.sm("derive", "par", "sib")
    p.commit()
    p.append("config/kid.yaml", "stats:\n  top_n: 2\n")
    p.sm("override", "kid", "stats_top_words")
    p.append("workflow/rules/kid.smk", "    params:\n        n=1\n")
    if sibling_override:
        p.sm("override", "sib", "stats_top_words")
        p.append("workflow/rules/sib.smk", "    params:\n        n=4\n")
    p.commit()


def test_promote_moves_keys_and_rules_and_freezes_child(example):
    p = example
    family(p)
    p.snakemake("kid")
    p.snakemake("par")
    out = p.sm("promote", "kid").stdout
    assert "Promoted kid into par; kid is now frozen." in out
    assert "/stats/top_n: 5 -> 2" in out and "stats_top_words_kid -> stats_top_words_par" in out
    assert "sib: /stats/top_n 5 -> 2; rule stats_top_words uses stats_top_words_par" in out
    p.commit()

    par = yamlio.load(p.root / "config/par.yaml")
    assert par == {"stats": {"top_n": 2}}
    assert "# Analysis par" in p.read("config/par.yaml")  # comments kept
    rules = p.read("workflow/rules/par.smk")
    assert "use rule stats_top_words as stats_top_words_par with:" in rules and "_kid" not in rules
    kid = yamlio.load(p.root / "config/kid.yaml")
    assert kid["frozen_from"] == "par" and kid["stats"] == {"top_n": 2}
    assert "use rule stats_top_words as stats_top_words_kid" in p.read("workflow/rules/kid.smk")
    ev_par = yamlio.load(p.root / "config/lineage/par.yaml")["events"][-1]
    ev_kid = yamlio.load(p.root / "config/lineage/kid.yaml")["events"][-1]
    assert ev_par["type"] == "promoted_into" and ev_par["from"] == "kid" and ev_par["keys"] == ["/stats/top_n"]
    assert ev_kid["type"] == "promote" and ev_kid["into"] == "par" and ev_kid["frozen_from"] == "par"
    assert (p.root / "results/par/modifications.smk").is_symlink()

    assert "Nothing to be done" in p.snakemake("kid", "-n").stdout
    assert jobs(p.snakemake("par", "-n")) == ["all", "stats_top_words_par"]
    p.snakemake("par")
    assert p.read("results/par/results/stats/top_words.tsv") == p.read("results/kid/results/stats/top_words.tsv")
    assert p.sm("check").returncode == 0


def test_three_way_conflicts(example):
    p = example
    p.sm("new", "par")
    p.commit()
    p.sm("derive", "par", "kid")
    p.commit()
    # kid: changes min_length and top_n, and pins samples to the value par had then
    p.append("config/kid.yaml", "count:\n  min_length: 4\nstats:\n  top_n: 2\nsamples: [s1, s2, s3]\n")
    # par, later: also changes min_length, and drops a sample
    p.append("config/par.yaml", "count:\n  min_length: 3\nsamples: [s1, s2]\n")
    p.commit()
    r = p.sm("promote", "kid", check=False)
    assert r.returncode == 2
    err = r.stderr
    assert "/count/min_length: baseline 1, par now 3, kid 4" in err
    assert "/samples: par keeps [\"s1\", \"s2\"]" in err
    assert "--accept-conflicts" in err
    assert state(p) == ("", [], [])

    out = p.sm("promote", "kid", "--accept-conflicts").stdout
    assert "kid's value is taken" in out
    par = yamlio.load(p.root / "config/par.yaml")
    assert par == {"count": {"min_length": 4}, "samples": ["s1", "s2"], "stats": {"top_n": 2}}
    ev = yamlio.load(p.root / "config/lineage/par.yaml")["events"][-1]
    assert ev["accepted_conflicts"] == ["/count/min_length"]


def test_preview_changes_nothing_and_sibling_conflict_blocks(example):
    p = example
    family(p, sibling_override=True)
    out = p.sm("promote", "kid", "--preview").stdout
    assert "preview: nothing was changed" in out
    assert "sib: Competing overrides of rule 'stats_top_words'" in out
    assert state(p) == ("", [], [])
    r = p.sm("promote", "kid", check=False)
    assert r.returncode == 2 and "blocks the promotion" in r.stderr
    assert state(p) == ("", [], [])
    out = p.sm("promote", "kid", "--accept-conflicts").stdout
    assert "they will stop at load until fixed" in out
    p.commit()
    r = p.snakemake("sib", "-n", check=False)
    assert r.returncode != 0 and "Competing overrides" in r.stdout + r.stderr


def test_childs_own_children_are_unaffected(example):
    p = example
    family(p)
    p.sm("derive", "kid", "grandkid")
    p.append("config/grandkid.yaml", "count:\n  min_length: 2\n")
    p.commit()
    values = lambda: [l for l in p.sm("show-config", "grandkid", "--plain").stdout.splitlines() if not l.startswith("#")]  # noqa: E731
    before = values()
    out = p.sm("promote", "kid").stdout
    assert "grandkid" in out and "now start from kid's snapshot" in out
    assert "grandkid:" not in out.split("Other live analyses that change:")[-1].split("To see")[0]
    p.commit()
    assert values() == before
    assert "chain: kid > grandkid" in p.sm("show-config", "grandkid").stdout
    assert "stats_top_words_kid" in jobs(p.snakemake("grandkid", "-n", "--forceall"))


def test_refusals(example):
    p = example
    family(p)
    cases = [
        ("par", "has no parent"),
    ]
    for name, msg in cases:
        r = p.sm("promote", name, check=False)
        assert r.returncode == 2 and msg in r.stderr, r.stderr
    # a child written by hand has no baseline
    p.write("config/hand.yaml", "parent: par\nstats:\n  top_n: 3\n")
    p.commit()
    r = p.sm("promote", "hand", check=False)
    assert r.returncode == 2 and "no derivation baseline" in r.stderr
    # nothing to move
    p.sm("derive", "par", "same")
    p.commit()
    r = p.sm("promote", "same", check=False)
    assert r.returncode == 2 and "Nothing to promote" in r.stderr and "snakemolt freeze same" in r.stderr
    # an override that extends the parent's own version needs a manual merge (version 1)
    p.sm("override", "par", "count_words")
    p.append("workflow/rules/par.smk", "    params:\n        x=1\n")
    p.commit()
    p.sm("override", "kid", "count_words")
    p.commit()
    r = p.sm("promote", "kid", check=False)
    assert r.returncode == 2 and "extends par's 'count_words_par'" in r.stderr and "by hand" in r.stderr
    p.git("reset", "--hard", "HEAD~1")
    # uncommitted parent file, lock in a sibling, frozen child, frozen parent
    p.append("config/par.yaml", "# edit\n")
    r = p.sm("promote", "kid", check=False)
    assert r.returncode == 2 and "uncommitted changes" in r.stderr and "config/par.yaml" in r.stderr
    p.git("checkout", "--", "config/par.yaml")
    lock = p.root / "results/sib/.snakemake/locks"
    lock.mkdir(parents=True)
    (lock / "0.input.lock").write_text("x")
    r = p.sm("promote", "kid", check=False)
    assert r.returncode == 2 and "results/sib" in r.stderr and "snakemake --unlock" in r.stderr
    (lock / "0.input.lock").unlink()
    p.sm("freeze", "sib")
    p.commit()
    r = p.sm("promote", "sib", check=False)
    assert r.returncode == 2 and "sib is frozen" in r.stderr
    p.sm("freeze", "par")
    p.commit()
    r = p.sm("promote", "kid", check=False)
    assert r.returncode == 2 and "parent par is frozen" in r.stderr
    assert state(p)[0] == ""


@pytest.mark.parametrize("point", ["before-apply", "after-write:config/par.yaml", "after-write:workflow/rules/par.smk"])
def test_fault_rolls_back_both(example, point):
    p = example
    family(p)
    r = p.sm("promote", "kid", check=False, extra_env={"SNAKEMOLT_FAULT_AT": point})
    assert r.returncode != 0 and "injected fault" in r.stderr
    assert state(p) == ("", [], [])
    r = p.sm("promote", "kid", check=False,
             extra_env={"SNAKEMOLT_FAULT_AT": point, "SNAKEMOLT_FAULT_MODE": "crash"})
    assert r.returncode == 99
    out = p.sm("promote", "kid")
    assert "rolled back the unfinished operation 'promote kid'" in out.stderr
    assert yamlio.load(p.root / "config/kid.yaml")["frozen_from"] == "par"


def test_promote_keeps_literals_and_renames_rule_references(example):
    p = example
    p.sm("new", "par")
    p.commit()
    p.sm("derive", "par", "kid")
    p.append("config/kid.yaml", "snakemolt: {targets: [results/note_kid.txt]}\n")
    p.write("workflow/rules/kid.smk", '''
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
''')
    p.commit()
    p.snakemake("kid")
    p.sm("promote", "kid")
    p.commit()
    text = p.read("workflow/rules/par.smk")
    assert "rule note_par:" in text and "rules.make_par.output" in text
    assert "# note_kid is a file label" in text
    p.snakemake("par")
    assert p.read("results/par/results/note_kid.txt") == p.read("results/kid/results/note_kid.txt")


def test_rule_right_below_the_module_comment_is_promoted(example):
    # With no blank line after '#: @module:', the whole file was taken as its header and dropped.
    p = example
    p.sm("new", "par")
    p.commit()
    p.sm("derive", "par", "kid")
    p.append("config/kid.yaml", "snakemolt: {targets: [results/extra.txt]}\n")
    p.write("workflow/rules/kid.smk",
            '#: @module: Child\nrule extra_kid:\n    output: "results/extra.txt"\n    shell: "echo hi > {output}"\n')
    p.commit()
    p.sm("promote", "kid")
    assert "rule extra_par:" in p.read("workflow/rules/par.smk")
    p.commit()
    p.sm("check")
    assert "extra_par" in jobs(p.snakemake("par", "-n"))


def test_promote_blocks_when_a_renamed_rule_would_not_reach_the_parent(example, monkeypatch):
    from snakemolt import overrides, promote
    from snakemolt.project import Project

    p = example
    p.sm("new", "par")
    p.commit()
    p.sm("derive", "par", "kid")
    p.write("workflow/rules/kid.smk",
            '#: @module: Child\n\nrule extra_kid:\n    output: "results/extra.txt"\n    shell: "echo hi > {output}"\n')
    p.commit()
    monkeypatch.setattr(overrides, "_split_header", lambda text: (text, ""))  # loses every rule
    plan = promote.make_plan(Project(p.root), "kid")
    assert any("would not reach par's rule file: extra_kid -> extra_par" in b for b in plan.blocked)


def test_promote_blocks_when_descendant_fails_schema(example):
    p = example
    p.append(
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
    p.sm("new", "par")
    p.commit()
    p.sm("derive", "par", "kid")
    p.sm("derive", "par", "sib")
    p.append("config/kid.yaml", "count: {min_length: 4}\nstats: {top_n: 2}\n")
    p.append("config/sib.yaml", "stats: {top_n: 10}\n")  # valid while par has min_length: 1
    p.commit()
    preview = p.sm("promote", "kid", "--preview").stdout
    assert "sib's configuration would not validate" in preview
    r = p.sm("promote", "kid", "--accept-conflicts", check=False)
    assert r.returncode == 2 and "sib's configuration would not validate" in r.stderr
    assert state(p) == ("", [], [])


def test_promote_preview_shows_blockers_instead_of_crashing_on_freeze_error(example):
    p = example
    p.sm("new", "par")
    p.commit()
    p.sm("derive", "par", "kid")
    p.sm("override", "kid", "count_words")
    p.sm("override", "par", "count_words")
    p.commit()
    r = p.sm("promote", "kid", "--preview")
    assert "Cannot promote:" in r.stdout and "preview: nothing was changed" in r.stdout
