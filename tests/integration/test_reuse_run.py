import base64
import errno
import os

import pytest

from snakemolt import yamlio

pytestmark = pytest.mark.integration

TOP = "results/stats/top_words.tsv"


def jobs(r):
    return sorted({l.split()[1].rstrip(":") for l in (r.stdout + r.stderr).splitlines() if l.startswith("rule ")})


def ran_par(p):
    p.sm("new", "par")
    p.commit()
    p.snakemake("par")
    return p


def nothing_created(p, child="kid"):
    assert not (p.root / f"config/{child}.yaml").exists()
    assert not (p.root / f"config/lineage/{child}.yaml").exists()
    assert not (p.root / f"results/{child}").exists()
    assert sorted(x.name for x in (p.root / "results").glob(".snakemolt-*")) == []
    j = p.root / ".snakemolt/journal"
    assert not j.is_dir() or not any(j.iterdir())


def test_reflink_reuse_reruns_only_what_changed(example, reflinks):
    p = ran_par(example)
    par_top = p.root / "results/par" / TOP
    before = (par_top.read_text(), par_top.stat().st_mtime_ns)
    out = p.sm("derive", "par", "kid", "--reuse-results").stdout
    assert "reusing par's results by reflink" in out
    p.commit()
    kid = p.root / "results/kid"
    assert (kid / TOP).stat().st_mtime_ns == before[1]
    assert os.readlink(kid / "config.yaml") == "../../config/kid.yaml"
    assert len(list((kid / ".runs/inherited").glob("*.yaml"))) == 1
    assert not list((kid / ".runs").glob("*.yaml"))
    reuse = yamlio.load(p.root / "config/lineage/kid.yaml")["derived"]["reuse"]
    assert reuse["method"] == "reflink" and reuse["metadata_records"] >= 5 and reuse["inherited_records"] == 1

    assert "Nothing to be done" in p.snakemake("kid", "-n").stdout
    p.append("config/kid.yaml", "stats:\n  top_n: 2\n")
    p.commit()
    assert jobs(p.snakemake("kid", "-n")) == ["all", "stats_top_words"]
    p.snakemake("kid")
    assert len((kid / TOP).read_text().splitlines()) == 3
    assert (par_top.read_text(), par_top.stat().st_mtime_ns) == before
    assert "Nothing to be done" in p.snakemake("par", "-n").stdout
    assert "last run succeeded" in p.sm("tree").stdout


@pytest.mark.parametrize("flag,method", [("--copy", "copy"), ("--hardlink", "hardlink")])
def test_copy_and_hardlink(example, flag, method):
    p = ran_par(example)
    out = p.sm("derive", "par", "kid", flag).stdout
    assert f"by {method}" in out
    assert ("hard links" in out) == (method == "hardlink")
    same = os.stat(p.root / "results/kid" / TOP).st_ino == os.stat(p.root / "results/par" / TOP).st_ino
    assert same == (method == "hardlink")
    p.commit()
    assert "Nothing to be done" in p.snakemake("kid", "-n").stdout


def test_dry_run_creates_nothing(example):
    p = ran_par(example)
    out = p.sm("derive", "par", "kid", "--reuse-results", "--dry-run").stdout
    assert "Reusing the results of 'par'" in out and "copy     works; needs" in out
    nothing_created(p)


def test_refuses_incomplete_outputs_and_missing_results(example):
    p = ran_par(example)
    marker = p.root / "results/par/.snakemake/incomplete" / base64.urlsafe_b64encode(TOP.encode()).decode()
    marker.parent.mkdir(parents=True, exist_ok=True)
    marker.write_text("")
    r = p.sm("derive", "par", "kid", "--reuse-results", check=False)
    assert r.returncode == 2 and "incomplete outputs" in r.stderr and TOP in r.stderr
    nothing_created(p)
    p.sm("new", "empty")
    p.commit()
    os.remove(p.root / "results/empty/workflow")
    os.remove(p.root / "results/empty/config.yaml")
    os.rmdir(p.root / "results/empty")
    r = p.sm("derive", "empty", "kid", "--reuse-results", check=False)
    assert r.returncode == 2 and "no results to reuse" in r.stderr
    nothing_created(p)


def test_fault_during_transfer_rolls_back(example):
    p = ran_par(example)
    r = p.sm("derive", "par", "kid", "--copy", check=False,
             extra_env={"SNAKEMOLT_FAULT_AT": "reuse-after-first-file"})
    assert r.returncode != 0 and "injected fault" in r.stderr
    nothing_created(p)
    r = p.sm("derive", "par", "kid", "--copy", check=False,
             extra_env={"SNAKEMOLT_FAULT_AT": "reuse-after-first-file", "SNAKEMOLT_FAULT_MODE": "crash"})
    assert r.returncode == 99
    assert list((p.root / "results").glob(".snakemolt-stage-*"))
    p.sm("new", "other")  # any lifecycle command recovers first
    nothing_created(p)


def test_unsupported_reflink_explains_the_options(example, monkeypatch):
    from snakemolt import lifecycle, reuse
    from snakemolt.errors import SnakemoltError
    from snakemolt.project import Project

    p = ran_par(example)

    def no_clone(src, dst):
        raise OSError(errno.EOPNOTSUPP, os.strerror(errno.EOPNOTSUPP), str(src))

    monkeypatch.setattr(reuse, "clone", no_clone)
    with pytest.raises(SnakemoltError) as e:
        lifecycle.derive(Project(p.root), "par", "kid", reuse=reuse.make_reuse("reflink"))
    msg = str(e.value)
    assert "Cannot clone files from results/par" in msg and "Nothing was created" in msg
    assert "--copy" in msg and "--hardlink" in msg and "--dry-run" in msg
    nothing_created(p)
    assert "reflink  does not work here" in reuse.report(Project(p.root), "par")


def test_hardlink_promotion_preserves_parent_metadata(example):
    p = ran_par(example)
    p.sm("derive", "par", "kid", "--hardlink")
    p.append("config/kid.yaml", "stats: {top_n: 2}\n")
    p.commit()
    metadata = ".snakemake/metadata/" + base64.urlsafe_b64encode(TOP.encode()).decode()
    parent = p.root / "results/par" / metadata
    before = parent.read_bytes()
    assert not parent.samefile(p.root / "results/kid" / metadata)
    p.snakemake("kid")
    assert parent.read_bytes() == before
    p.sm("promote", "kid")
    p.commit()
    p.snakemake("par")
    assert p.read("results/par/" + TOP) == p.read("results/kid/" + TOP)
    assert len(p.read("results/par/" + TOP).splitlines()) == 3


def meta_path(out):
    return ".snakemake/metadata/" + base64.urlsafe_b64encode(out.encode()).decode()


def test_outputs_without_metadata_stay_behind_and_are_rebuilt(example):
    # Snakemake keeps an output that has no metadata record even when its params change,
    # so reuse leaves such a file behind and the child's run rebuilds it.
    p = ran_par(example)
    p.sm("derive", "par", "kid", "--copy")
    p.commit()
    p.snakemake("kid", "--cleanup-metadata", TOP)
    note = f"1 file(s) without current Snakemake metadata stay behind ({TOP})"
    assert note in p.sm("derive", "kid", "grand", "--copy", "--dry-run").stdout
    for method in ("--copy", "--hardlink"):
        p.sm("delete", "grand", "--workdir", check=False)
        out = p.sm("derive", "kid", "grand", method).stdout
        assert note in out
        g = p.root / "results/grand"
        assert not (g / TOP).exists() and (g / "results/count/s1.counts.tsv").is_file()
        assert jobs(p.snakemake("grand", "-n")) == ["all", "stats_top_words"]
        p.commit()


def test_rewritten_output_with_a_stale_record_stays_behind(example):
    # --drop-metadata rewrites TOP for top_n 2 but leaves par's record (top_n 5) in place;
    # reused into an analysis with top_n 5, that record would make the top-2 file look current.
    p = ran_par(example)
    p.sm("derive", "par", "kid", "--copy")
    p.append("config/kid.yaml", "stats: {top_n: 2}\n")
    p.commit()
    p.snakemake("kid", "--drop-metadata")
    assert p.read("results/kid/" + TOP) != p.read("results/par/" + TOP)
    assert f"stay behind ({TOP})" in p.sm("derive", "kid", "back", "--copy").stdout
    p.write("config/back.yaml", p.read("config/back.yaml") + "stats: {top_n: 5}\n")
    p.commit()
    p.snakemake("back")
    assert p.read("results/back/" + TOP) == p.read("results/par/" + TOP)


def test_unreadable_metadata_blocks_reuse(example):
    p = ran_par(example)
    p.write("results/par/" + meta_path(TOP), "{")
    r = p.sm("derive", "par", "kid", "--copy", check=False)
    assert r.returncode == 2 and "unreadable" in r.stderr
    nothing_created(p)
    assert "Blocked:" in p.sm("derive", "par", "kid", "--copy", "--dry-run").stdout


def test_run_without_metadata_reuses_no_outputs(example):
    p = example
    p.sm("new", "par")
    p.commit()
    p.snakemake("par", "--drop-metadata")
    assert "stay behind" in p.sm("derive", "par", "kid", "--copy").stdout
    assert sorted(f for f in (p.root / "results/kid/results").rglob("*") if f.is_file()) == []
    assert "count_words" in jobs(p.snakemake("kid", "-n"))


def test_benchmarks_stay_behind_without_blocking_reuse(example):
    p = example
    p.append("workflow/rules/count.smk", """
rule bench_copy:
    input: "results/count/all.counts.tsv"
    output: "results/bench/out.txt"
    benchmark: "results/bench/bench.tsv"
    shell: "cp {input} {output}"
""")
    p.sm("new", "par")
    p.commit()
    p.snakemake("par", "all", "results/bench/out.txt")
    assert (p.root / "results/par/results/bench/bench.tsv").is_file()
    p.sm("derive", "par", "kid", "--copy")
    k = p.root / "results/kid/results/bench"
    assert (k / "out.txt").is_file() and not (k / "bench.tsv").exists()
    assert "Nothing to be done" in p.snakemake("kid", "-n", "all", "results/bench/out.txt").stdout


def test_params_snakemake_cannot_serialize_do_not_force_reruns(example):
    # Snakemolt leaves Snakemake's params check alone: a fingerprint of every param value
    # made a job with such a param rerun on every invocation.
    p = example
    p.append("workflow/rules/count.smk", """
rule settings:
    output: "results/settings.txt"
    params:
        n=1,
        helper=object(),
    shell: "echo {params.n} > {output}"
""")
    p.sm("new", "par")
    p.commit()
    p.snakemake("par", "settings")
    assert "Nothing to be done" in p.snakemake("par", "-n", "settings").stdout


DIR_RULE = """
rule make_dir:
    output: {wrap}("results/dir/out")
    shell: "mkdir -p {{output}} && echo hi > {{output}}/a.txt"
"""


def test_directory_output_without_metadata_is_not_recreated_empty(example):
    # An empty copy of the directory, with the parent's mtime, looked complete to Snakemake.
    p = example
    p.append("workflow/rules/count.smk", DIR_RULE.format(wrap="directory"))
    p.sm("new", "par")
    p.commit()
    p.snakemake("par", "results/dir/out", "--drop-metadata")
    out = p.sm("derive", "par", "kid", "--copy").stdout
    assert "stay behind" in out and "0 metadata records" in out
    assert not (p.root / "results/kid/results/dir").exists()
    assert jobs(p.snakemake("kid", "-n", "results/dir/out")) == ["make_dir"]


def test_stale_records_are_not_copied(example):
    p = ran_par(example)
    p.snakemake("par", "--drop-metadata", "--forcerun", "stats_top_words")
    p.sm("derive", "par", "kid", "--copy")
    kid = p.root / "results/kid"
    assert not (kid / TOP).exists() and not (kid / meta_path(TOP)).exists()
    assert (kid / meta_path("results/count/all.counts.tsv")).is_file()


def test_protected_directory_keeps_its_mode_and_can_be_deleted(example):
    p = example
    p.append("workflow/rules/count.smk", DIR_RULE.format(wrap="protected(directory") .replace('out")', 'out"))'))
    p.sm("new", "par")
    p.commit()
    p.snakemake("par", "results/dir/out")
    src = p.root / "results/par/results/dir/out"
    assert not os.access(src, os.W_OK)
    p.sm("derive", "par", "kid", "--copy")
    p.commit()
    dst = p.root / "results/kid/results/dir/out"
    assert (dst / "a.txt").is_file() and not os.access(dst, os.W_OK)
    p.sm("delete", "kid", "--workdir")
    assert not (p.root / "results/kid").exists()
    assert list((p.root / "results").glob(".snakemolt-*")) == []


def test_touched_output_stays_behind_and_is_rebuilt(example):
    p = ran_par(example)
    p.sm("derive", "par", "kid", "--copy")
    p.append("config/kid.yaml", "stats: {top_n: 2}\n")
    p.commit()
    p.snakemake("kid", "--touch")
    dry = p.sm("derive", "kid", "grand", "--copy", "--dry-run").stdout
    note = f"1 file(s) of jobs last run with --touch stay behind ({TOP}): --touch updated their metadata"
    assert note in dry and "without current Snakemake metadata" not in dry
    out = p.sm("derive", "kid", "grand", "--copy").stdout
    assert note in out and "without current Snakemake metadata" not in out
    grand = p.root / "results/grand"
    assert not (grand / TOP).exists() and not (grand / meta_path(TOP)).exists()
    assert (grand / "results/count/all.counts.tsv").is_file()
    assert jobs(p.snakemake("grand", "-n")) == ["all", "stats_top_words"]
    p.snakemake("grand")
    assert len((grand / TOP).read_text().splitlines()) == 3
    # a later real run without Snakemolt's hooks leaves no record to vouch for the file
    p.snakemake("kid", "--no-hooks", "--forcerun", "stats_top_words")
    out2 = p.sm("derive", "kid", "grand2", "--copy").stdout
    assert f"without a matching run record stay behind ({TOP})" in out2
    # a recorded run does
    p.snakemake("kid", "--forcerun", "stats_top_words")
    out3 = p.sm("derive", "kid", "grand3", "--copy").stdout
    assert "stay behind" not in out3
    assert len((p.root / "results/grand3" / TOP).read_text().splitlines()) == 3


def test_damaged_run_record_blocks_reuse_with_clear_error(example):
    p = ran_par(example)
    rec = next((p.root / "results/par/.runs").glob("*.yaml"))
    rec.write_text("bad: [\n")
    r = p.sm("derive", "par", "kid", "--copy", check=False)
    assert r.returncode == 2 and "Cannot reuse results/par: damaged run record" in r.stderr
    nothing_created(p)
    assert "Blocked: Cannot reuse results/par: damaged run record" in p.sm(
        "derive", "par", "kid", "--copy", "--dry-run"
    ).stdout


def test_log_of_a_touched_job_gets_the_touch_note(example):
    p = example
    p.append("workflow/rules/count.smk", """
rule logged:
    input: "results/count/all.counts.tsv"
    output: "results/logged.txt"
    log: "logs/logged.log"
    shell: "cp {input} {output} && echo done > {log}"
""")
    p.sm("new", "par")
    p.commit()
    p.snakemake("par", "results/logged.txt")
    p.snakemake("par", "--touch", "--forcerun", "logged", "results/logged.txt")
    out = p.sm("derive", "par", "kid", "--copy").stdout
    assert "2 file(s) of jobs last run with --touch stay behind (logs/logged.log, results/logged.txt)" in out
    assert "without current Snakemake metadata" not in out
    assert not (p.root / "results/kid/logs/logged.log").exists()


def derive_reused_and_clean(p, parent, method, edit="", targets=()):
    """Derive a reused and a clean child of ``parent``, give both ``edit``, run both.

    Returns what reuse printed. Reuse is right only if both children end with the same files.
    """
    out = p.sm("derive", parent, "reused", method).stdout
    p.sm("derive", parent, "clean")
    for child in ("reused", "clean"):
        p.append(f"config/{child}.yaml", edit)
    p.commit()
    p.snakemake("reused", *targets)
    p.snakemake("clean", *targets)
    return out


def assert_same_results(p, *files):
    for f in files:
        assert p.read(f"results/reused/{f}") == p.read(f"results/clean/{f}"), f


@pytest.mark.parametrize("method,cleaned", [("--copy", ("s1", "s2", "s3")), ("--hardlink", ("s1",))])
def test_outputs_made_from_files_that_stay_behind_are_rebuilt(example, method, cleaned):
    # Without the count files' records, the reused merge and summary looked current to Snakemake,
    # which then never rebuilt the counts for the child's new min_length.
    p = ran_par(example)
    p.snakemake("par", "--cleanup-metadata", *[f"results/count/{s}.counts.tsv" for s in cleaned])
    out = derive_reused_and_clean(p, "par", method, "count: {min_length: 6}\n")
    assert "made from files that stay behind also stay behind (results/count/all.counts.tsv" in out
    assert_same_results(p, TOP, "results/count/all.counts.tsv")


def test_deleted_temp_outputs_with_records_are_not_left_behind(example):
    p = example
    p.append("workflow/rules/count.smk", """
rule tmp_upper:
    input: "results/count/all.counts.tsv"
    output: temp("results/tmp/upper.tsv")
    shell: "tr a-z A-Z < {input} > {output}"

rule from_tmp:
    input: "results/tmp/upper.tsv"
    output: "results/from_tmp.tsv"
    shell: "head -n 3 {input} > {output}"
""")
    p.sm("new", "par")
    p.commit()
    targets = ("all", "results/from_tmp.tsv")
    p.snakemake("par", *targets)
    assert not (p.root / "results/par/results/tmp/upper.tsv").exists()
    out = derive_reused_and_clean(p, "par", "--copy", "count: {min_length: 6}\n", targets)
    assert "stay behind" not in out
    assert_same_results(p, TOP, "results/from_tmp.tsv")


def test_unrecorded_touch_stays_behind(example):
    # --touch with --no-hooks refreshes the metadata and no run record says so.
    p = ran_par(example)
    p.append("config/par.yaml", "stats: {top_n: 2}\n")
    p.commit()
    p.snakemake("par", "--touch", "--no-hooks")
    out = derive_reused_and_clean(p, "par", "--copy")
    assert f"without a matching run record stay behind ({TOP})" in out
    assert_same_results(p, TOP)
    assert len(p.read(f"results/reused/{TOP}").splitlines()) == 3


PAIR = """
rule make_pair:
    output: a="results/pair/a", b="results/pair/b"
    params: n=config["stats"]["top_n"]
    shell: "echo {params.n} > {output.a}; cp {output.a} {output.b}"

rule final_pair:
    input: "results/pair/b"
    output: "results/pair/final"
    shell: "cp {input} {output}"
"""


@pytest.mark.parametrize("method", ["--copy", "--hardlink"])
@pytest.mark.parametrize("target", ["results/pair/final", "results/pair/b"])
def test_outputs_of_a_job_whose_other_output_lacks_metadata_stay_behind(example, method, target):
    # Snakemake checks a job's params only if every output has a record: with a's gone, a reused b
    # (and final, made from it) looked current although the child's top_n changed.
    p = example
    p.append("workflow/rules/count.smk", PAIR)
    p.sm("new", "par")
    p.commit()
    p.snakemake("par", "results/pair/final")
    p.snakemake("par", "--cleanup-metadata", "results/pair/a")
    out = derive_reused_and_clean(p, "par", method, "stats: {top_n: 2}\n", targets=[target])
    assert "of jobs with another output that stays behind also stay behind (results/pair/b" in out
    assert p.read(f"results/reused/{target}").strip() == "2"
    assert_same_results(p, target)


def test_outputs_of_older_records_stay_behind_with_the_rule_s_other_outputs(example):
    # Records written before writers named their job: every output a rule wrote in that run counts
    # as one job.
    p = example
    p.append("workflow/rules/count.smk", PAIR)
    p.sm("new", "par")
    p.commit()
    p.snakemake("par", "results/pair/final")
    for rec in (p.root / "results/par/.runs").glob("*.yaml"):
        data = yamlio.load(rec)
        for w in data["writers"]:
            w.pop("job", None)
        rec.write_text(yamlio.dumps(data))
    p.snakemake("par", "--cleanup-metadata", "results/pair/a")
    derive_reused_and_clean(p, "par", "--copy", "stats: {top_n: 2}\n", targets=["results/pair/final"])
    assert p.read("results/reused/results/pair/final").strip() == "2"


@pytest.mark.parametrize("method", ["--copy", "--hardlink", "--reuse-results"])
def test_adding_sibling_output_in_child_reruns_reused_producer(example, method):
    # A rule gains a new output in the child (via config or override) while an existing output
    # has valid metadata from the parent. Requesting only the downstream target must rerun
    # the producer and consumer instead of keeping the stale parent value.
    p = example
    p.append("workflow/rules/count.smk", """
rule first:
    output: ["results/b"] + (["results/a"] if config["stats"]["top_n"] == 2 else [])
    params: n=config["stats"]["top_n"]
    shell: "for f in {output}; do echo {params.n} > $f; done"

rule last:
    input: "results/b"
    output: "results/final"
    shell: "cp {input} {output}"
""")
    p.sm("new", "par")
    p.commit()
    p.snakemake("par", "results/final")
    assert p.read("results/par/results/final").strip() == "5"
    if method == "--reuse-results":
        dry = p.sm("derive", "par", "probe_kid", "--reuse-results", "--dry-run").stdout
        if "reflink  does not work here" in dry:
            pytest.skip("reflinks unsupported on this filesystem")
    p.sm("derive", "par", "kid", method)
    p.append("config/kid.yaml", "stats: {top_n: 2}\n")
    p.commit()
    p.snakemake("kid", "results/final")
    assert p.read("results/kid/results/final").strip() == "2"
    # Second run has complete metadata for both outputs: nothing to do
    assert "Nothing to be done" in p.snakemake("kid", "-n", "results/final").stdout

    # Same scenario when a child override adds the sibling output
    p.sm("derive", "par", "ovkid", method)
    p.write(
        "workflow/rules/ovkid.smk",
        "#: @module: ovkid\n\n#: @summary: add sibling output\n"
        "use rule first as first_ovkid with:\n"
        '    output: ["results/b", "results/a"]\n'
        "    params: n=2\n",
    )
    p.sm("restore")
    p.commit()
    p.snakemake("ovkid", "results/final")
    assert p.read("results/ovkid/results/final").strip() == "2"


@pytest.mark.parametrize("method", ["--copy", "--hardlink"])
def test_adding_sibling_output_after_checkpoint_schedules_on_first_run(example, method):
    p = example
    p.append("workflow/rules/count.smk", """
checkpoint choose:
    output: "results/selection"
    params: n=config["stats"]["top_n"]
    shell: "echo b > {output}"

rule first:
    output: ["results/b"] + (["results/a"] if config["stats"]["top_n"] == 2 else [])
    params: n=config["stats"]["top_n"]
    shell: "for f in {output}; do echo {params.n} > $f; done"

def picked(wc):
    with open(checkpoints.choose.get().output[0]) as f:
        return "results/" + f.read().strip()

rule last:
    input: picked
    output: "results/final"
    shell: "cp {input} {output}"
""")
    p.sm("new", "par")
    p.commit()
    p.snakemake("par", "results/final")
    assert p.read("results/par/results/final").strip() == "5"
    p.sm("derive", "par", "kid", method)
    p.append("config/kid.yaml", "stats: {top_n: 2}\n")
    p.commit()
    # Must succeed on the very first run without -R or retry and produce 2
    p.snakemake("kid", "results/final")
    assert p.read("results/kid/results/final").strip() == "2"
    assert "Nothing to be done" in p.snakemake("kid", "-n", "results/final").stdout
