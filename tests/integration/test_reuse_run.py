import base64
import errno
import os

import pytest

from snakemolt import yamlio

pytestmark = pytest.mark.integration

TOP_WORDS_OUTPUT = "results/stats/top_words.tsv"


def scheduled_rules(command_result):
    return sorted(
        {
            line.split()[1].rstrip(":")
            for line in (command_result.stdout + command_result.stderr).splitlines()
            if line.startswith("rule ")
        }
    )


def run_parent_analysis(project):
    project.snakemolt("new", "par")
    project.commit()
    project.snakemake("par")
    return project


def assert_no_child_created(project, child="kid"):
    assert not (project.root / f"config/{child}.yaml").exists()
    assert not (project.root / f"config/lineage/{child}.yaml").exists()
    assert not (project.root / f"results/{child}").exists()
    assert sorted(entry.name for entry in (project.root / "results").glob(".snakemolt-*")) == []
    journal_dir = project.root / ".snakemolt/journal"
    assert not journal_dir.is_dir() or not any(journal_dir.iterdir())


def test_reflink_reuse_reruns_only_what_changed(example, reflinks):
    project = run_parent_analysis(example)
    parent_top_words = project.root / "results/par" / TOP_WORDS_OUTPUT
    before = (parent_top_words.read_text(), parent_top_words.stat().st_mtime_ns)
    derive_output = project.snakemolt("derive", "par", "kid", "--reuse-results").stdout
    assert "reusing par's results by reflink" in derive_output
    project.commit()
    child_workdir = project.root / "results/kid"
    assert (child_workdir / TOP_WORDS_OUTPUT).stat().st_mtime_ns == before[1]
    assert os.readlink(child_workdir / "config.yaml") == "../../config/kid.yaml"
    assert len(list((child_workdir / ".runs/inherited").glob("*.yaml"))) == 1
    assert not list((child_workdir / ".runs").glob("*.yaml"))
    reuse = yamlio.load(project.root / "config/lineage/kid.yaml")["derived"]["reuse"]
    assert reuse["method"] == "reflink" and reuse["metadata_records"] >= 5 and reuse["inherited_records"] == 1

    assert "Nothing to be done" in project.snakemake("kid", "-n").stdout
    project.append("config/kid.yaml", "stats:\n  top_n: 2\n")
    project.commit()
    assert scheduled_rules(project.snakemake("kid", "-n")) == ["all", "stats_top_words"]
    project.snakemake("kid")
    assert len((child_workdir / TOP_WORDS_OUTPUT).read_text().splitlines()) == 3
    assert (parent_top_words.read_text(), parent_top_words.stat().st_mtime_ns) == before
    assert "Nothing to be done" in project.snakemake("par", "-n").stdout
    assert "last run succeeded" in project.snakemolt("tree").stdout


@pytest.mark.parametrize("flag,method", [("--copy", "copy"), ("--hardlink", "hardlink")])
def test_copy_and_hardlink(example, flag, method):
    project = run_parent_analysis(example)
    derive_output = project.snakemolt("derive", "par", "kid", flag).stdout
    assert f"by {method}" in derive_output
    assert ("hard links" in derive_output) == (method == "hardlink")
    shares_inode = (
        os.stat(project.root / "results/kid" / TOP_WORDS_OUTPUT).st_ino
        == os.stat(project.root / "results/par" / TOP_WORDS_OUTPUT).st_ino
    )
    assert shares_inode == (method == "hardlink")
    project.commit()
    assert "Nothing to be done" in project.snakemake("kid", "-n").stdout


def test_dry_run_creates_nothing(example):
    project = run_parent_analysis(example)
    derive_output = project.snakemolt("derive", "par", "kid", "--reuse-results", "--dry-run").stdout
    assert "Reusing the results of 'par'" in derive_output and "copy     works; needs" in derive_output
    assert_no_child_created(project)


def test_refuses_incomplete_outputs_and_missing_results(example):
    project = run_parent_analysis(example)
    marker = (
        project.root
        / "results/par/.snakemake/incomplete"
        / base64.urlsafe_b64encode(TOP_WORDS_OUTPUT.encode()).decode()
    )
    marker.parent.mkdir(parents=True, exist_ok=True)
    marker.write_text("")
    command_result = project.snakemolt("derive", "par", "kid", "--reuse-results", check=False)
    assert (
        command_result.returncode == 2
        and "incomplete outputs" in command_result.stderr
        and TOP_WORDS_OUTPUT in command_result.stderr
    )
    assert_no_child_created(project)
    project.snakemolt("new", "empty")
    project.commit()
    os.remove(project.root / "results/empty/workflow")
    os.remove(project.root / "results/empty/config.yaml")
    os.rmdir(project.root / "results/empty")
    command_result = project.snakemolt("derive", "empty", "kid", "--reuse-results", check=False)
    assert command_result.returncode == 2 and "no results to reuse" in command_result.stderr
    assert_no_child_created(project)


def test_fault_during_transfer_rolls_back(example):
    project = run_parent_analysis(example)
    command_result = project.snakemolt(
        "derive",
        "par",
        "kid",
        "--copy",
        check=False,
        extra_env={"SNAKEMOLT_FAULT_AT": "reuse-after-first-file"},
    )
    assert command_result.returncode != 0 and "injected fault" in command_result.stderr
    assert_no_child_created(project)
    command_result = project.snakemolt(
        "derive",
        "par",
        "kid",
        "--copy",
        check=False,
        extra_env={"SNAKEMOLT_FAULT_AT": "reuse-after-first-file", "SNAKEMOLT_FAULT_MODE": "crash"},
    )
    assert command_result.returncode == 99
    assert list((project.root / "results").glob(".snakemolt-stage-*"))
    project.snakemolt("new", "other")  # any lifecycle command recovers first
    assert_no_child_created(project)


def test_unsupported_reflink_explains_the_options(example, monkeypatch):
    from snakemolt import lifecycle, reuse
    from snakemolt.errors import SnakemoltError
    from snakemolt.project import Project

    project = run_parent_analysis(example)

    def raise_unsupported_clone(source_path, destination_path):
        raise OSError(errno.EOPNOTSUPP, os.strerror(errno.EOPNOTSUPP), str(source_path))

    monkeypatch.setattr(reuse, "clone", raise_unsupported_clone)
    with pytest.raises(SnakemoltError) as clone_error:
        lifecycle.derive(Project(project.root), "par", "kid", reuse=reuse.make_reuse("reflink"))
    message = str(clone_error.value)
    assert "Cannot clone files from results/par" in message and "Nothing was created" in message
    assert "--copy" in message and "--hardlink" in message and "--dry-run" in message
    assert_no_child_created(project)
    assert "reflink  does not work here" in reuse.report(Project(project.root), "par")


def test_hardlink_promotion_preserves_parent_metadata(example):
    project = run_parent_analysis(example)
    project.snakemolt("derive", "par", "kid", "--hardlink")
    project.append("config/kid.yaml", "stats: {top_n: 2}\n")
    project.commit()
    metadata = ".snakemake/metadata/" + base64.urlsafe_b64encode(TOP_WORDS_OUTPUT.encode()).decode()
    parent = project.root / "results/par" / metadata
    before = parent.read_bytes()
    assert not parent.samefile(project.root / "results/kid" / metadata)
    project.snakemake("kid")
    assert parent.read_bytes() == before
    project.snakemolt("promote", "kid")
    project.commit()
    project.snakemake("par")
    assert project.read("results/par/" + TOP_WORDS_OUTPUT) == project.read("results/kid/" + TOP_WORDS_OUTPUT)
    assert len(project.read("results/par/" + TOP_WORDS_OUTPUT).splitlines()) == 3


def metadata_path(output_path):
    return ".snakemake/metadata/" + base64.urlsafe_b64encode(output_path.encode()).decode()


def test_outputs_without_metadata_stay_behind_and_are_rebuilt(example):
    # Snakemake keeps an output that has no metadata record even when its params change,
    # so reuse leaves such a file behind and the child's run rebuilds it.
    project = run_parent_analysis(example)
    project.snakemolt("derive", "par", "kid", "--copy")
    project.commit()
    project.snakemake("kid", "--cleanup-metadata", TOP_WORDS_OUTPUT)
    note = f"1 file(s) without current Snakemake metadata stay behind ({TOP_WORDS_OUTPUT})"
    assert note in project.snakemolt("derive", "kid", "grand", "--copy", "--dry-run").stdout
    for method in ("--copy", "--hardlink"):
        project.snakemolt("delete", "grand", "--workdir", check=False)
        derive_output = project.snakemolt("derive", "kid", "grand", method).stdout
        assert note in derive_output
        grandchild_workdir = project.root / "results/grand"
        assert (
            not (grandchild_workdir / TOP_WORDS_OUTPUT).exists()
            and (grandchild_workdir / "results/count/s1.counts.tsv").is_file()
        )
        assert scheduled_rules(project.snakemake("grand", "-n")) == ["all", "stats_top_words"]
        project.commit()


def test_rewritten_output_with_a_stale_record_stays_behind(example):
    # --drop-metadata rewrites TOP for top_n 2 but leaves par's record (top_n 5) in place;
    # reused into an analysis with top_n 5, that record would make the top-2 file look current.
    project = run_parent_analysis(example)
    project.snakemolt("derive", "par", "kid", "--copy")
    project.append("config/kid.yaml", "stats: {top_n: 2}\n")
    project.commit()
    project.snakemake("kid", "--drop-metadata")
    assert project.read("results/kid/" + TOP_WORDS_OUTPUT) != project.read("results/par/" + TOP_WORDS_OUTPUT)
    assert f"stay behind ({TOP_WORDS_OUTPUT})" in project.snakemolt("derive", "kid", "back", "--copy").stdout
    project.write("config/back.yaml", project.read("config/back.yaml") + "stats: {top_n: 5}\n")
    project.commit()
    project.snakemake("back")
    assert project.read("results/back/" + TOP_WORDS_OUTPUT) == project.read("results/par/" + TOP_WORDS_OUTPUT)


def test_unreadable_metadata_blocks_reuse(example):
    project = run_parent_analysis(example)
    project.write("results/par/" + metadata_path(TOP_WORDS_OUTPUT), "{")
    command_result = project.snakemolt("derive", "par", "kid", "--copy", check=False)
    assert command_result.returncode == 2 and "unreadable" in command_result.stderr
    assert_no_child_created(project)
    assert "Blocked:" in project.snakemolt("derive", "par", "kid", "--copy", "--dry-run").stdout


def test_run_without_metadata_reuses_no_outputs(example):
    project = example
    project.snakemolt("new", "par")
    project.commit()
    project.snakemake("par", "--drop-metadata")
    assert "stay behind" in project.snakemolt("derive", "par", "kid", "--copy").stdout
    assert (
        sorted(
            filename for filename in (project.root / "results/kid/results").rglob("*") if filename.is_file()
        )
        == []
    )
    assert "count_words" in scheduled_rules(project.snakemake("kid", "-n"))


def test_benchmarks_stay_behind_without_blocking_reuse(example):
    project = example
    project.append(
        "workflow/rules/count.smk",
        """
rule bench_copy:
    input: "results/count/all.counts.tsv"
    output: "results/bench/out.txt"
    benchmark: "results/bench/bench.tsv"
    shell: "cp {input} {output}"
""",
    )
    project.snakemolt("new", "par")
    project.commit()
    project.snakemake("par", "all", "results/bench/out.txt")
    assert (project.root / "results/par/results/bench/bench.tsv").is_file()
    project.snakemolt("derive", "par", "kid", "--copy")
    benchmark_dir = project.root / "results/kid/results/bench"
    assert (benchmark_dir / "out.txt").is_file() and not (benchmark_dir / "bench.tsv").exists()
    assert "Nothing to be done" in project.snakemake("kid", "-n", "all", "results/bench/out.txt").stdout


def test_params_snakemake_cannot_serialize_do_not_force_reruns(example):
    # Snakemolt leaves Snakemake's params check alone: a fingerprint of every param value
    # made a job with such a param rerun on every invocation.
    project = example
    project.append(
        "workflow/rules/count.smk",
        """
rule settings:
    output: "results/settings.txt"
    params:
        n=1,
        helper=object(),
    shell: "echo {params.n} > {output}"
""",
    )
    project.snakemolt("new", "par")
    project.commit()
    project.snakemake("par", "settings")
    assert "Nothing to be done" in project.snakemake("par", "-n", "settings").stdout


DIRECTORY_OUTPUT_RULE = """
rule make_dir:
    output: {wrap}("results/dir/out")
    shell: "mkdir -p {{output}} && echo hi > {{output}}/a.txt"
"""


def test_directory_output_without_metadata_is_not_recreated_empty(example):
    # An empty copy of the directory, with the parent's mtime, looked complete to Snakemake.
    project = example
    project.append("workflow/rules/count.smk", DIRECTORY_OUTPUT_RULE.format(wrap="directory"))
    project.snakemolt("new", "par")
    project.commit()
    project.snakemake("par", "results/dir/out", "--drop-metadata")
    derive_output = project.snakemolt("derive", "par", "kid", "--copy").stdout
    assert "stay behind" in derive_output and "0 metadata records" in derive_output
    assert not (project.root / "results/kid/results/dir").exists()
    assert scheduled_rules(project.snakemake("kid", "-n", "results/dir/out")) == ["make_dir"]


def test_stale_records_are_not_copied(example):
    project = run_parent_analysis(example)
    project.snakemake("par", "--drop-metadata", "--forcerun", "stats_top_words")
    project.snakemolt("derive", "par", "kid", "--copy")
    child_workdir = project.root / "results/kid"
    assert (
        not (child_workdir / TOP_WORDS_OUTPUT).exists()
        and not (child_workdir / metadata_path(TOP_WORDS_OUTPUT)).exists()
    )
    assert (child_workdir / metadata_path("results/count/all.counts.tsv")).is_file()


def test_protected_directory_keeps_its_mode_and_can_be_deleted(example):
    project = example
    project.append(
        "workflow/rules/count.smk",
        DIRECTORY_OUTPUT_RULE.format(wrap="protected(directory").replace('out")', 'out"))'),
    )
    project.snakemolt("new", "par")
    project.commit()
    project.snakemake("par", "results/dir/out")
    source_dir = project.root / "results/par/results/dir/out"
    assert not os.access(source_dir, os.W_OK)
    project.snakemolt("derive", "par", "kid", "--copy")
    project.commit()
    destination_dir = project.root / "results/kid/results/dir/out"
    assert (destination_dir / "a.txt").is_file() and not os.access(destination_dir, os.W_OK)
    project.snakemolt("delete", "kid", "--workdir")
    assert not (project.root / "results/kid").exists()
    assert list((project.root / "results").glob(".snakemolt-*")) == []


def test_touched_output_stays_behind_and_is_rebuilt(example):
    project = run_parent_analysis(example)
    project.snakemolt("derive", "par", "kid", "--copy")
    project.append("config/kid.yaml", "stats: {top_n: 2}\n")
    project.commit()
    project.snakemake("kid", "--touch")
    preview_output = project.snakemolt("derive", "kid", "grand", "--copy", "--dry-run").stdout
    note = f"1 file(s) of jobs last run with --touch stay behind ({TOP_WORDS_OUTPUT}): --touch updated their metadata"
    assert note in preview_output and "without current Snakemake metadata" not in preview_output
    derive_output = project.snakemolt("derive", "kid", "grand", "--copy").stdout
    assert note in derive_output and "without current Snakemake metadata" not in derive_output
    grandchild_workdir = project.root / "results/grand"
    assert (
        not (grandchild_workdir / TOP_WORDS_OUTPUT).exists()
        and not (grandchild_workdir / metadata_path(TOP_WORDS_OUTPUT)).exists()
    )
    assert (grandchild_workdir / "results/count/all.counts.tsv").is_file()
    assert scheduled_rules(project.snakemake("grand", "-n")) == ["all", "stats_top_words"]
    project.snakemake("grand")
    assert len((grandchild_workdir / TOP_WORDS_OUTPUT).read_text().splitlines()) == 3
    # a later real run without Snakemolt's hooks leaves no record to vouch for the file
    project.snakemake("kid", "--no-hooks", "--forcerun", "stats_top_words")
    unrecorded_derive_output = project.snakemolt("derive", "kid", "grand2", "--copy").stdout
    assert f"without a matching run record stay behind ({TOP_WORDS_OUTPUT})" in unrecorded_derive_output
    # a recorded run does
    project.snakemake("kid", "--forcerun", "stats_top_words")
    recorded_derive_output = project.snakemolt("derive", "kid", "grand3", "--copy").stdout
    assert "stay behind" not in recorded_derive_output
    assert len((project.root / "results/grand3" / TOP_WORDS_OUTPUT).read_text().splitlines()) == 3


def test_damaged_run_record_blocks_reuse_with_clear_error(example):
    project = run_parent_analysis(example)
    record_path = next((project.root / "results/par/.runs").glob("*.yaml"))
    record_path.write_text("bad: [\n")
    command_result = project.snakemolt("derive", "par", "kid", "--copy", check=False)
    assert (
        command_result.returncode == 2
        and "Cannot reuse results/par: damaged run record" in command_result.stderr
    )
    assert_no_child_created(project)
    assert (
        "Blocked: Cannot reuse results/par: damaged run record"
        in project.snakemolt("derive", "par", "kid", "--copy", "--dry-run").stdout
    )


def test_log_of_a_touched_job_gets_the_touch_note(example):
    project = example
    project.append(
        "workflow/rules/count.smk",
        """
rule logged:
    input: "results/count/all.counts.tsv"
    output: "results/logged.txt"
    log: "logs/logged.log"
    shell: "cp {input} {output} && echo done > {log}"
""",
    )
    project.snakemolt("new", "par")
    project.commit()
    project.snakemake("par", "results/logged.txt")
    project.snakemake("par", "--touch", "--forcerun", "logged", "results/logged.txt")
    derive_output = project.snakemolt("derive", "par", "kid", "--copy").stdout
    assert (
        "2 file(s) of jobs last run with --touch stay behind (logs/logged.log, results/logged.txt)"
        in derive_output
    )
    assert "without current Snakemake metadata" not in derive_output
    assert not (project.root / "results/kid/logs/logged.log").exists()


def derive_reused_and_clean_children(project, parent, method, edit="", targets=()):
    """Derive a reused and a clean child of ``parent``, give both ``edit``, run both.

    Returns what reuse printed. Reuse is right only if both children end with the same files.
    """
    derive_output = project.snakemolt("derive", parent, "reused", method).stdout
    project.snakemolt("derive", parent, "clean")
    for child in ("reused", "clean"):
        project.append(f"config/{child}.yaml", edit)
    project.commit()
    project.snakemake("reused", *targets)
    project.snakemake("clean", *targets)
    return derive_output


def assert_same_results(project, *files):
    for relative_path in files:
        assert project.read(f"results/reused/{relative_path}") == project.read(
            f"results/clean/{relative_path}"
        ), relative_path


@pytest.mark.parametrize("method,cleaned", [("--copy", ("s1", "s2", "s3")), ("--hardlink", ("s1",))])
def test_outputs_made_from_files_that_stay_behind_are_rebuilt(example, method, cleaned):
    # Without the count files' records, the reused merge and summary looked current to Snakemake,
    # which then never rebuilt the counts for the child's new min_length.
    project = run_parent_analysis(example)
    project.snakemake(
        "par", "--cleanup-metadata", *[f"results/count/{sample_name}.counts.tsv" for sample_name in cleaned]
    )
    derive_output = derive_reused_and_clean_children(project, "par", method, "count: {min_length: 6}\n")
    assert "made from files that stay behind also stay behind (results/count/all.counts.tsv" in derive_output
    assert_same_results(project, TOP_WORDS_OUTPUT, "results/count/all.counts.tsv")


def test_deleted_temp_outputs_with_records_are_not_left_behind(example):
    project = example
    project.append(
        "workflow/rules/count.smk",
        """
rule tmp_upper:
    input: "results/count/all.counts.tsv"
    output: temp("results/tmp/upper.tsv")
    shell: "tr a-z A-Z < {input} > {output}"

rule from_tmp:
    input: "results/tmp/upper.tsv"
    output: "results/from_tmp.tsv"
    shell: "head -n 3 {input} > {output}"
""",
    )
    project.snakemolt("new", "par")
    project.commit()
    targets = ("all", "results/from_tmp.tsv")
    project.snakemake("par", *targets)
    assert not (project.root / "results/par/results/tmp/upper.tsv").exists()
    derive_output = derive_reused_and_clean_children(project, "par", "--copy", "count: {min_length: 6}\n", targets)
    assert "stay behind" not in derive_output
    assert_same_results(project, TOP_WORDS_OUTPUT, "results/from_tmp.tsv")


def test_unrecorded_touch_stays_behind(example):
    # --touch with --no-hooks refreshes the metadata and no run record says so.
    project = run_parent_analysis(example)
    project.append("config/par.yaml", "stats: {top_n: 2}\n")
    project.commit()
    project.snakemake("par", "--touch", "--no-hooks")
    derive_output = derive_reused_and_clean_children(project, "par", "--copy")
    assert f"without a matching run record stay behind ({TOP_WORDS_OUTPUT})" in derive_output
    assert_same_results(project, TOP_WORDS_OUTPUT)
    assert len(project.read(f"results/reused/{TOP_WORDS_OUTPUT}").splitlines()) == 3


PAIRED_OUTPUT_RULES = """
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
    project = example
    project.append("workflow/rules/count.smk", PAIRED_OUTPUT_RULES)
    project.snakemolt("new", "par")
    project.commit()
    project.snakemake("par", "results/pair/final")
    project.snakemake("par", "--cleanup-metadata", "results/pair/a")
    derive_output = derive_reused_and_clean_children(
        project, "par", method, "stats: {top_n: 2}\n", targets=[target]
    )
    assert "of jobs with another output that stays behind also stay behind (results/pair/b" in derive_output
    assert project.read(f"results/reused/{target}").strip() == "2"
    assert_same_results(project, target)


def test_outputs_of_older_records_stay_behind_with_the_rule_s_other_outputs(example):
    # Records written before writers named their job: every output a rule wrote in that run counts
    # as one job.
    project = example
    project.append("workflow/rules/count.smk", PAIRED_OUTPUT_RULES)
    project.snakemolt("new", "par")
    project.commit()
    project.snakemake("par", "results/pair/final")
    for record_path in (project.root / "results/par/.runs").glob("*.yaml"):
        data = yamlio.load(record_path)
        for writer in data["writers"]:
            writer.pop("job", None)
        record_path.write_text(yamlio.dumps(data))
    project.snakemake("par", "--cleanup-metadata", "results/pair/a")
    derive_reused_and_clean_children(
        project, "par", "--copy", "stats: {top_n: 2}\n", targets=["results/pair/final"]
    )
    assert project.read("results/reused/results/pair/final").strip() == "2"


@pytest.mark.parametrize("method", ["--copy", "--hardlink", "--reuse-results"])
def test_adding_sibling_output_in_child_reruns_reused_producer(example, method):
    # A rule gains a new output in the child (via config or override) while an existing output
    # has valid metadata from the parent. Requesting only the downstream target must rerun
    # the producer and consumer instead of keeping the stale parent value.
    project = example
    project.append(
        "workflow/rules/count.smk",
        """
rule first:
    output: ["results/b"] + (["results/a"] if config["stats"]["top_n"] == 2 else [])
    params: n=config["stats"]["top_n"]
    shell: "for f in {output}; do echo {params.n} > $f; done"

rule last:
    input: "results/b"
    output: "results/final"
    shell: "cp {input} {output}"
""",
    )
    project.snakemolt("new", "par")
    project.commit()
    project.snakemake("par", "results/final")
    assert project.read("results/par/results/final").strip() == "5"
    if method == "--reuse-results":
        preview_output = project.snakemolt("derive", "par", "probe_kid", "--reuse-results", "--dry-run").stdout
        if "reflink  does not work here" in preview_output:
            pytest.skip("reflinks unsupported on this filesystem")
    project.snakemolt("derive", "par", "kid", method)
    project.append("config/kid.yaml", "stats: {top_n: 2}\n")
    project.commit()
    project.snakemake("kid", "results/final")
    assert project.read("results/kid/results/final").strip() == "2"
    # Second run has complete metadata for both outputs: nothing to do
    assert "Nothing to be done" in project.snakemake("kid", "-n", "results/final").stdout

    # Same scenario when a child override adds the sibling output
    project.snakemolt("derive", "par", "ovkid", method)
    project.write(
        "workflow/rules/ovkid.smk",
        "#: @module: ovkid\n\n#: @summary: add sibling output\n"
        "use rule first as first_ovkid with:\n"
        '    output: ["results/b", "results/a"]\n'
        "    params: n=2\n",
    )
    project.snakemolt("restore")
    project.commit()
    project.snakemake("ovkid", "results/final")
    assert project.read("results/ovkid/results/final").strip() == "2"


@pytest.mark.parametrize("method", ["--copy", "--hardlink"])
def test_adding_sibling_output_after_checkpoint_schedules_on_first_run(example, method):
    project = example
    project.append(
        "workflow/rules/count.smk",
        """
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
""",
    )
    project.snakemolt("new", "par")
    project.commit()
    project.snakemake("par", "results/final")
    assert project.read("results/par/results/final").strip() == "5"
    project.snakemolt("derive", "par", "kid", method)
    project.append("config/kid.yaml", "stats: {top_n: 2}\n")
    project.commit()
    # Must succeed on the very first run without -R or retry and produce 2
    project.snakemake("kid", "results/final")
    assert project.read("results/kid/results/final").strip() == "2"
    assert "Nothing to be done" in project.snakemake("kid", "-n", "results/final").stdout
