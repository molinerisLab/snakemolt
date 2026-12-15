import os

import pytest

from snakemolt import yamlio

pytestmark = pytest.mark.integration

TOP = "results/stats/top_words.tsv"


def setup_par_kid(p, reuse=False):
    p.sm("new", "par")
    p.commit()
    if reuse:
        p.snakemake("par")
        p.sm("derive", "par", "kid", "--copy")
    else:
        p.sm("derive", "par", "kid")
    p.append("config/kid.yaml", "stats:\n  top_n: 2\n")
    p.sm("override", "kid", "stats_top_words")
    p.append("workflow/rules/kid.smk", "    params:\n        n=1\n")
    p.commit()


def lines(r):
    return (r.stdout + r.stderr).splitlines()


def test_diff_now_and_recorded(example):
    p = example
    setup_par_kid(p)
    out = lines(p.sm("diff", "par", "kid"))
    assert "  /stats/top_n: 5 | 2" in out
    assert "  stats_top_words: stats_top_words (shared rule) | stats_top_words_kid" in out
    p.sm("derive", "par", "twin")
    p.commit()
    assert "No differences" in p.sm("diff", "par", "twin").stdout

    r = p.sm("diff", "par", "kid", "--recorded", check=False)
    assert r.returncode == 2 and "par has no recorded run" in r.stderr
    p.snakemake("par")
    p.snakemake("kid")
    out = lines(p.sm("diff", "par", "kid", "--recorded"))
    assert out[0].startswith("par: run ") and out[1].startswith("kid: run ")
    assert "  /stats/top_n: 5 | 2" in out


def test_diff_sees_changed_text_of_a_frozen_copy(example):
    p = example
    p.sm("new", "par")
    p.commit()
    p.sm("override", "par", "stats_top_words")
    p.append("workflow/rules/par.smk", "    params:\n        n=3\n")
    p.commit()
    p.sm("derive", "par", "snap")
    p.commit()
    p.sm("freeze", "snap")
    p.commit()
    assert "No differences" in p.sm("diff", "par", "snap").stdout
    p.write("workflow/rules/par.smk", p.read("workflow/rules/par.smk").replace("n=3", "n=4"))
    p.commit()
    out = lines(p.sm("diff", "par", "snap"))
    assert "  stats_top_words: same versions | different text in stats_top_words_par" in out


def test_trace_own_inherited_unrecorded_and_touched(example):
    p = example
    setup_par_kid(p, reuse=True)
    p.snakemake("kid")
    out = p.sm("trace", f"results/kid/{TOP}").stdout
    assert "writer state: recorded" in out and "rule: stats_top_words_kid" in out
    assert "results/kid/.runs/" in out and "inherited" not in out
    # reused from the parent: the record comes from .runs/inherited
    out = p.sm("trace", "results/kid/results/count/s1.counts.tsv").stdout
    assert "inherited: written in par before its results were reused" in out
    # given relative to the working directory
    out = p.sm_in("results/kid", "trace", "results/count/s1.counts.tsv").stdout
    assert "kid:results/count/s1.counts.tsv" in out

    # a write without Snakemolt's hooks has no record
    p.snakemake("par", "--no-hooks", "-R", "stats_top_words")
    out = p.sm("trace", f"results/par/{TOP}").stdout
    assert "warning: Snakemake's metadata shows a later write" in out

    # --touch: the record knows it did not write content
    p.snakemake("kid", "--touch", "--forceall")
    out = p.sm("trace", f"results/kid/{TOP}").stdout
    assert "writer state: unknown" in out and "--touch" in out

    r = p.sm("trace", "config/par.yaml", check=False)
    assert r.returncode == 2 and "not inside an analysis working directory" in r.stderr
    out = p.sm("trace", "results/kid/nothing.txt").stdout
    assert "does not exist now" in out and "No run record and no Snakemake metadata" in out


def test_diff_two_outputs(example):
    p = example
    setup_par_kid(p)
    p.snakemake("par")
    p.snakemake("kid")
    out = lines(p.sm("diff", f"results/par/{TOP}", f"results/kid/{TOP}"))
    assert out[0].startswith(f"par:{TOP} written by: run ")
    assert any(l.endswith("/stats/top_n: 5 | 2") for l in out)


def test_delete(example):
    p = example
    setup_par_kid(p)
    p.snakemake("kid")
    r = p.sm("delete", "par", check=False)
    assert r.returncode == 2 and "live children (kid)" in r.stderr
    out = p.sm("delete", "kid").stdout
    assert "Deleted analysis 'kid'" in out and "results/kid was kept" in out
    for rel in ("config/kid.yaml", "workflow/rules/kid.smk", "config/lineage/kid.yaml"):
        assert not (p.root / rel).exists()
    assert (p.root / "results/kid" / TOP).exists()
    p.commit()
    r = p.sm("check")
    assert any(l.startswith("warning: results/kid: is a working directory of no analysis") for l in lines(r))

    # frozen children keep their history; --workdir removes the results too
    p.sm("derive", "par", "f")
    p.commit()
    p.sm("freeze", "f")
    p.commit()
    out = p.sm("delete", "par", "--workdir").stdout
    assert "Frozen analyses (f) keep 'frozen_from: par'" in out
    assert not (p.root / "results/par").exists()
    p.commit()
    assert "from par, deleted" in p.sm("tree").stdout
    assert yamlio.load(p.root / "config/f.yaml")["frozen_from"] == "par"


def test_delete_refuses_dirty_and_running_and_rolls_back(example):
    p = example
    p.sm("new", "a")
    p.commit()
    p.snakemake("a")
    p.append("config/a.yaml", "# edit\n")
    r = p.sm("delete", "a", check=False)
    assert r.returncode == 2 and "uncommitted changes" in r.stderr
    p.git("checkout", "--", "config/a.yaml")
    r = p.sm("delete", "a", "--workdir", check=False, extra_env={"SNAKEMOLT_FAULT_AT": "after-trash:a"})
    assert r.returncode != 0 and "injected fault" in r.stderr
    assert (p.root / "config/a.yaml").exists() and (p.root / "results/a" / TOP).exists()
    r = p.sm("delete", "a", "--workdir", check=False,
             extra_env={"SNAKEMOLT_FAULT_AT": "after-trash:a", "SNAKEMOLT_FAULT_MODE": "crash"})
    assert r.returncode == 99 and not (p.root / "results/a").exists()
    p.sm("new", "b")  # recovers
    assert (p.root / "config/a.yaml").exists() and (p.root / "results/a" / TOP).exists()
    assert p.git("status", "--porcelain").strip() == "?? config/b.yaml"
    os.makedirs(p.root / "results/a/.snakemake/locks", exist_ok=True)
    (p.root / "results/a/.snakemake/locks/0.input.lock").write_text("x")
    r = p.sm("delete", "a", check=False)
    assert r.returncode == 2 and "snakemake --unlock" in r.stderr


def test_delete_requires_exact_spelling_and_readable_children(example):
    p = example
    p.sm("new", "base")
    p.commit()
    p.sm("derive", "base", "kid")
    p.commit()
    for name in ("BASE", "Defaults"):
        assert p.sm("delete", name, "--workdir", check=False).returncode == 2
    assert (p.root / "config/defaults.yaml").exists()
    p.write("config/kid.yaml", "parent: [\n")
    assert p.sm("delete", "base", "--workdir", check=False).returncode == 2
    assert (p.root / "config/base.yaml").exists() and (p.root / "results/base").exists()


@pytest.mark.parametrize("flag", ["--no-hooks", "--touch", "--drop-metadata"])
def test_diff_rejects_unconfirmed_writer(example, flag):
    p = example
    p.sm("new", "par")
    p.commit()
    p.snakemake("par")
    p.sm("derive", "par", "kid", "--copy")
    p.append("config/kid.yaml", "stats: {top_n: 2}\n")
    p.commit()
    a, b = [f"results/{name}/{TOP}" for name in ("par", "kid")]
    assert "inherited" in p.sm("diff", a, b).stdout
    p.snakemake("kid", flag)
    result = p.sm("diff", a, b, check=False)
    assert result.returncode == 2 and "writer state: unknown" in result.stderr
    assert "written by:" not in result.stderr
    # reuse, like diff, needs a run record that vouches for the output
    out = p.sm("derive", "kid", "other", "--copy").stdout
    assert f"stay behind ({TOP})" in out


def test_delete_refuses_an_ignored_file_git_never_saw(example):
    p = example
    p.sm("new", "secret")
    p.append(".git/info/exclude", "config/secret.yaml\n")
    p.append("config/secret.yaml", "stats: {top_n: 111}\n")
    r = p.sm("delete", "secret", check=False)
    assert r.returncode == 2 and "config/secret.yaml (ignored by Git, so in no commit)" in r.stderr
    assert (p.root / "config/secret.yaml").is_file()


@pytest.mark.parametrize("where", ["gitignore", "global"])
def test_new_refuses_a_file_git_ignores(example, tmp_path, where):
    p = example
    if where == "gitignore":
        p.append(".gitignore", "config/hidden.yaml\n")
        p.commit()
    else:
        (tmp_path / "global-ignore").write_text("hidden.yaml\n")
        p.git("config", "core.excludesFile", str(tmp_path / "global-ignore"))
    r = p.sm("new", "hidden", check=False)
    assert r.returncode == 2 and "config/hidden.yaml" in r.stderr and "ignored by Git" in r.stderr
    assert not (p.root / "config/hidden.yaml").exists()


def test_diff_sees_rules_each_analysis_adds(example):
    p = example
    p.sm("new", "base")
    p.commit()
    for a in ("kid", "other"):
        p.sm("derive", "base", a)
        p.write(f"workflow/rules/{a}.smk", f'#: @module: {a}\n\n#: @summary: x\nrule extra_{a}:\n'
                f'    output: "results/extra.txt"\n    shell: "echo {a} > {{output}}"\n')
    p.sm("restore")
    p.commit()
    out = p.sm("diff", "kid", "other").stdout
    assert "Added rules (kid | other):" in out and "No differences" not in out
    assert "  extra_kid: added | (none)" in out and "  extra_other: (none) | added" in out
    for a in ("kid", "other"):
        p.snakemake(a, "results/extra.txt")
    out = p.sm("diff", "--recorded", "kid", "other").stdout
    assert "  extra_kid: added | (none)" in out and "No differences" not in out
    out = p.sm("diff", "results/kid/results/extra.txt", "results/other/results/extra.txt").stdout
    assert "Producing rule (" in out and "extra_kid | extra_other" in out and "No differences" not in out


def test_run_reading_an_ignored_file_is_recorded_as_dirty(example):
    # A rule file Git ignores is in no commit: a clone of the recorded commit would run differently.
    p = example
    p.sm("new", "base")
    p.commit()
    p.append(".git/info/exclude", "workflow/rules/base.smk\n")
    p.write("workflow/rules/base.smk", "#: @module: b\n\n#: @summary: x\n"
            "use rule stats_top_words as stats_top_words_base with:\n    params:\n        n=2\n")
    r = p.snakemake("base")
    assert "workflow/rules/base.smk is ignored by Git" in r.stderr
    rec = p.records("base")[-1]
    assert rec["git"]["dirty"] and rec["git"]["ignored_inputs"] == ["workflow/rules/base.smk"]
    patch = p.read(f"results/base/.runs/{rec['git']['patch']}")
    assert "stats_top_words_base" in patch
    assert "+ uncommitted changes" in p.sm("trace", f"results/base/{TOP}").stdout
    r = p.sm("derive", "base", "kid", check=False)
    assert r.returncode == 2 and "workflow/rules/base.smk" in r.stderr


def test_delete_refuses_changes_git_does_not_show(example):
    p = example
    p.sm("new", "a")
    p.commit()
    p.git("update-index", "--assume-unchanged", "config/a.yaml")
    p.append("config/a.yaml", "stats: {top_n: 9}\n")
    assert p.git("status", "--porcelain") == ""
    r = p.sm("delete", "a", check=False)
    assert r.returncode == 2 and "config/a.yaml" in r.stderr
    assert (p.root / "config/a.yaml").is_file()


def test_new_accepts_a_file_a_negated_pattern_unignores(example):
    p = example
    p.append(".gitignore", "config/*.yaml\n!config/kept.yaml\n")
    p.commit()
    p.sm("new", "kept")
    assert (p.root / "config/kept.yaml").is_file()


def test_older_record_without_added_rules_is_not_compared(example):
    p = example
    p.sm("new", "par")
    p.write("workflow/rules/par.smk", '#: @module: par\n\n#: @summary: x\nrule extra_par:\n'
            '    output: "results/extra.txt"\n    shell: "echo p > {output}"\n')
    p.commit()
    p.sm("derive", "par", "kid")
    p.commit()
    for a in ("par", "kid"):
        p.snakemake(a, "results/extra.txt")
    rec = sorted((p.root / "results/par/.runs").glob("*.yaml"))[-1]
    data = yamlio.load(rec)
    del data["added_rules"]  # as written before added-rule fingerprints
    rec.write_text(yamlio.dumps(data))
    out = p.sm("diff", "--recorded", "par", "kid").stdout
    assert "Added rules" not in out and "predates added-rule fingerprints" in out


def test_check_flags_analysis_files_git_ignores(example):
    p = example
    p.sm("new", "base")
    p.commit()
    p.append(".git/info/exclude", "workflow/rules/base.smk\n")
    p.write("workflow/rules/base.smk", "#: @module: b\n\n#: @summary: x\n"
            "use rule stats_top_words as stats_top_words_base with:\n    params:\n        n=3\n")
    r = p.sm("check", check=False)
    assert r.returncode == 1 and "workflow/rules/base.smk: is ignored by Git" in r.stdout + r.stderr


def test_delete_refuses_an_untracked_link_to_a_committed_file(example):
    p = example
    p.sm("new", "base")
    p.commit()
    os.symlink("base.yaml", p.root / "config/alias.yaml")
    r = p.sm("delete", "alias", check=False)
    assert r.returncode == 2 and "config/alias.yaml" in r.stderr
    assert (p.root / "config/alias.yaml").is_symlink()
    # Once committed, delete removes the symlink cleanly (follow_links=False)
    p.commit()
    p.sm("delete", "alias")
    assert not os.path.lexists(p.root / "config/alias.yaml")


def test_diff_cross_fingerprint_version_and_parenthesized_shell(example):
    p = example
    p.sm("new", "par")
    p.write(
        "workflow/rules/par.smk",
        '#: @module: par\n\n#: @summary: x\n'
        'rule extra_par:\n'
        '    output: "results/extra.txt"\n'
        '    shell:\n'
        '        (\n'
        '"echo red > {output}"\n'
        ')\n',
    )
    p.commit()
    p.sm("derive", "par", "kid")
    p.commit()
    p.sm("freeze", "kid")
    p.commit()
    p.write("workflow/rules/kid.smk", p.read("workflow/rules/kid.smk").replace("red", "blue"))
    p.commit()
    p.snakemake("par", "results/extra.txt")
    p.snakemake("kid", "results/extra.txt")
    assert "added, different text" in p.sm("diff", "par", "kid").stdout
    assert "added, different text" in p.sm("diff", "--recorded", "par", "kid").stdout
    assert "added, different text" in p.sm("diff", "results/par/results/extra.txt",
                                           "results/kid/results/extra.txt").stdout
    # 1) One unversioned record vs version 2: skips text hashes with predate note
    par_rec = sorted((p.root / "results/par/.runs").glob("*.yaml"))[-1]
    kid_rec = sorted((p.root / "results/kid/.runs").glob("*.yaml"))[-1]
    par_data = yamlio.load(par_rec)
    kid_data = yamlio.load(kid_rec)
    del par_data["fingerprint_version"]
    par_rec.write_text(yamlio.dumps(par_data))
    out1 = p.sm("diff", "--recorded", "par", "kid").stdout
    assert "predates versioned rule fingerprints" in out1 and "different text" not in out1
    # 2) Two unversioned records with different hashes: still skips text hashes (no false diff)
    del kid_data["fingerprint_version"]
    kid_rec.write_text(yamlio.dumps(kid_data))
    out2 = p.sm("diff", "--recorded", "par", "kid").stdout
    assert "predates versioned rule fingerprints" in out2 and "different text" not in out2
    out2_files = p.sm("diff", "results/par/results/extra.txt", "results/kid/results/extra.txt").stdout
    assert "predates versioned rule fingerprints" in out2_files and "different text" not in out2_files
    # 3) Two explicitly different fingerprint versions (1 vs 2): reports format mismatch
    par_data["fingerprint_version"] = 1
    kid_data["fingerprint_version"] = 2
    par_rec.write_text(yamlio.dumps(par_data))
    kid_rec.write_text(yamlio.dumps(kid_data))
    out3 = p.sm("diff", "--recorded", "par", "kid").stdout
    assert "different rule-fingerprint formats (1 vs 2)" in out3 and "different text" not in out3


def test_diff_and_promote_distinguish_bool_from_int(example):
    p = example
    schema_text = p.read("workflow/schemas/config.schema.yaml")
    p.write(
        "workflow/schemas/config.schema.yaml",
        schema_text.replace("properties:\n", "properties:\n  flag: {type: [boolean, integer]}\n", 1),
    )
    p.append("config/defaults.yaml", "flag: 1\n")
    p.sm("new", "par")
    p.commit()
    p.sm("derive", "par", "kid")
    p.append("config/kid.yaml", "flag: true\n")
    p.commit()
    out = p.sm("diff", "par", "kid").stdout
    assert "/flag: 1 | true" in out
    out_p = p.sm("promote", "kid").stdout
    assert "/flag: 1 -> true" in out_p
    assert yamlio.load(p.root / "config/par.yaml")["flag"] is True


def test_legacy_interrupted_record_rejected_by_trace_diff_and_reuse(example):
    p = example
    p.sm("new", "par")
    p.commit()
    p.snakemake("par")
    rec_path = sorted((p.root / "results/par/.runs").glob("*.yaml"))[-1]
    data = yamlio.load(rec_path)
    # Legacy interrupted record where writers still say state: recorded
    data["outcome"] = "interrupted"
    rec_path.write_text(yamlio.dumps(data))
    tr = p.sm("trace", "results/par/results/stats/top_words.tsv").stdout
    assert "writer state: unknown" in tr and "the run was killed" in tr
    r = p.sm("diff", "results/par/results/stats/top_words.tsv",
             "results/par/results/stats/top_words.tsv", check=False)
    assert r.returncode == 2
    out = p.sm("derive", "par", "kid", "--copy").stdout
    assert "without a matching run record stay behind" in out
    assert not (p.root / "results/kid/results/stats/top_words.tsv").exists()


def test_delete_rechecks_content_when_git_trusts_cached_stat(example):
    p = example
    p.sm("new", "base")
    p.write("config/base.yaml", "stats: {top_n: 1}\n")
    p.commit()
    p.git("config", "core.trustctime", "false")
    path = p.root / "config/base.yaml"
    stamp = (1700000000, 1700000000)
    os.utime(path, stamp)
    p.git("update-index", "--refresh")
    path.write_text("stats: {top_n: 2}\n")
    os.utime(path, stamp)
    assert p.git("status", "--porcelain") == ""
    result = p.sm("delete", "base", check=False)
    assert result.returncode != 0 and "config/base.yaml" in result.stderr
    assert path.read_text() == "stats: {top_n: 2}\n"


def test_numeric_types_survive_recorded_diff_and_promote(example):
    p = example
    path = "workflow/schemas/config.schema.yaml"
    p.write(path, p.read(path).replace("properties:\n", "properties:\n  scale: {type: number}\n", 1))
    p.append("config/defaults.yaml", "scale: 1\n")
    p.sm("new", "par")
    p.commit()
    p.sm("derive", "par", "kid")
    p.append("config/kid.yaml", "scale: 1.0\n")
    p.commit()
    for name in ("par", "kid"):
        p.snakemake(name, TOP)
    for args in [("par", "kid"), ("--recorded", "par", "kid"),
                 (f"results/par/{TOP}", f"results/kid/{TOP}")]:
        assert "/scale: 1 | 1.0" in p.sm("diff", *args).stdout
    assert "/scale: 1 -> 1.0" in p.sm("promote", "kid").stdout
    assert type(yamlio.load(p.root / "config/par.yaml")["scale"]) is float
