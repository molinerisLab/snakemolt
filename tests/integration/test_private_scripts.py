"""Integration acceptance tests for private managed scripts (T10, T11, T13, T14)."""

import hashlib
import os
import subprocess
import sys

import pytest

from snakemolt import yamlio

from .conftest import WorkflowProject, build_reference_tree, hash_files

pytestmark = pytest.mark.integration

TOP_WORDS_OUTPUT = "results/stats/top_words.tsv"
SHARED_SCRIPT = "workflow/modules/stats/workflow/scripts/top_words.py"


def directory_hashes(root) -> dict[str, str]:
    file_hashes = {}
    if not root.exists():
        return file_hashes
    for file_path in sorted(root.rglob("*")):
        if file_path.is_file():
            file_hashes[file_path.relative_to(root).as_posix()] = hashlib.sha256(file_path.read_bytes()).hexdigest()
    return file_hashes


def test_t10_private_script_lifecycle_and_selective_promotion(example):
    project = build_reference_tree(example, c_child=True)
    shared_orig = project.read(SHARED_SCRIPT)

    # B copies shared script and modifies it.
    parent_override_output = project.snakemolt("override", "B", "stats_top_words", "--script").stdout
    assert "workflow/analysis_scripts/B/stats_top_words/top_words.py" in parent_override_output
    assert "left unchanged" in parent_override_output
    b_script = "workflow/analysis_scripts/B/stats_top_words/top_words.py"
    assert not (project.root / b_script).is_symlink()
    assert (project.root / b_script).stat().st_nlink == 1
    assert project.read(b_script) == shared_orig
    # Refuses overwrite.
    assert project.snakemolt("override", "B", "stats_top_words", "--script", check=False).returncode == 2
    project.write(b_script, 'open(snakemake.output.top, "w").write(f"B:{snakemake.params.n}\\n")\n')
    # Refuses C copy while B's script is dirty.
    assert project.snakemolt("override", "C", "stats_top_words", "--script", check=False).returncode == 2
    project.commit("B private script")

    # C copies B's effective private script (not shared!) and modifies it.
    c_script = "workflow/analysis_scripts/C/stats_top_words/top_words.py"
    child_override_output = project.snakemolt("override", "C", "stats_top_words", "--script").stdout
    assert "from B:" in child_override_output
    assert project.read(c_script) == project.read(b_script)
    project.write(c_script, 'open(snakemake.output.top, "w").write(f"C_FIX:{snakemake.params.n}\\n")\n')
    project.commit("C private script fix")

    # Intervening B binding blocks C -> A promotion.
    masked_promotion = project.snakemolt("promote", "C", "--to", "A", "--script", "stats_top_words", check=False)
    assert (
        masked_promotion.returncode == 2
        and "B" in masked_promotion.stderr
        and "masked" in masked_promotion.stderr.lower()
    )

    # Promote C -> B succeeds (note: B has not changed since C copied? Wait: C was derived before B added its script!).
    # So C's derivation baseline for B had shared script, whereas B now has B's private script -> conflict detected!
    conflict_result = project.snakemolt("promote", "C", "--to", "B", "--script", "stats_top_words", check=False)
    assert conflict_result.returncode == 2 and "Conflict" in conflict_result.stderr

    # Now derive C2 AFTER B's private script (clean baseline!), copy and fix script, promote C2 -> B.
    project.snakemolt("derive", "B", "C2")
    project.commit("derive C2")
    project.snakemolt("derive", "C2", "H2")
    project.commit("derive C2 -> H2 after B script")
    project.snakemolt("override", "C2", "stats_top_words", "--script")
    c2_script = "workflow/analysis_scripts/C2/stats_top_words/top_words.py"
    c2_body = 'open(snakemake.output.top, "w").write(f"C2_FIX:{snakemake.params.n}\\n")\n'
    project.write(c2_script, c2_body)
    project.commit("C2 private script fix")

    promotion_output = project.snakemolt("promote", "C2", "--to", "B", "--script", "stats_top_words").stdout
    assert "Selectively promoted 1 item(s) from C2 into B" in promotion_output
    assert project.read(b_script) == c2_body
    assert not (project.root / "workflow/analysis_scripts/C2").exists()
    assert project.read(SHARED_SCRIPT) == shared_orig
    assert yamlio.load(project.root / "config/C2.yaml")["parent"] == "B"
    project.commit("promote C2 script -> B")
    assert project.snakemolt("check").returncode == 0

    for name in ("A", "B", "D", "E", "C2", "H2"):
        project.snakemake(name)
    assert project.read(f"results/B/{TOP_WORDS_OUTPUT}") == "C2_FIX:5\n"
    assert project.read(f"results/D/{TOP_WORDS_OUTPUT}") == "C2_FIX:5\n"
    assert project.read(f"results/C2/{TOP_WORDS_OUTPUT}") == "C2_FIX:5\n"
    assert project.read(f"results/H2/{TOP_WORDS_OUTPUT}") == "C2_FIX:5\n"
    assert project.read(f"results/A/{TOP_WORDS_OUTPUT}").startswith("word\tcount\n")
    assert project.read(f"results/E/{TOP_WORDS_OUTPUT}") == project.read(f"results/A/{TOP_WORDS_OUTPUT}")

    # Promoting E's script to root A never modifies the shared module script!
    project.snakemolt("override", "E", "stats_top_words", "--script")
    e_script = "workflow/analysis_scripts/E/stats_top_words/top_words.py"
    project.write(e_script, 'open(snakemake.output.top, "w").write("ROOT_FIX\\n")\n')
    project.commit("E script")
    project.snakemolt("promote", "E", "--to", "A", "--script", "stats_top_words")
    assert project.read(SHARED_SCRIPT) == shared_orig
    assert (project.root / "workflow/analysis_scripts/A/stats_top_words/top_words.py").is_file()
    assert not (project.root / "workflow/analysis_scripts/E").exists()
    project.commit("promote E script -> A")
    project.snakemake("A")
    project.snakemake("X")
    assert project.read(f"results/A/{TOP_WORDS_OUTPUT}") == "ROOT_FIX\n"
    assert project.read(f"results/X/{TOP_WORDS_OUTPUT}").startswith("word\tcount\n")  # independent root unaffected!


def test_t11_freeze_materializes_inherited_script_and_delete_safety(example):
    project = example
    project.snakemolt("new", "A")
    project.commit()
    project.snakemolt("derive", "A", "B")
    project.commit()
    project.snakemolt("override", "B", "stats_top_words", "--script")
    b_script = "workflow/analysis_scripts/B/stats_top_words/top_words.py"
    project.write(b_script, 'open(snakemake.output.top, "w").write("SNAP_V1\\n")\n')
    project.commit("B script v1")

    project.snakemolt("derive", "B", "F")
    project.commit()
    command_output = project.snakemolt("freeze", "F").stdout
    assert "copied private scripts" in command_output
    f_script = "workflow/analysis_scripts/F/stats_top_words/top_words.py"
    assert project.read(f_script) == 'open(snakemake.output.top, "w").write("SNAP_V1\\n")\n'
    assert not (project.root / f_script).is_symlink()
    project.commit("freeze F")

    # Modify B's script and derive G from F.
    project.write(b_script, 'open(snakemake.output.top, "w").write("B_V2\\n")\n')
    project.snakemolt("derive", "F", "G")
    project.commit("B v2, derive G")
    for name in ("B", "F", "G"):
        project.snakemake(name)
    assert project.read(f"results/B/{TOP_WORDS_OUTPUT}") == "B_V2\n"
    assert project.read(f"results/F/{TOP_WORDS_OUTPUT}") == "SNAP_V1\n"
    assert project.read(f"results/G/{TOP_WORDS_OUTPUT}") == "SNAP_V1\n"

    # Unmanaged helper under B's managed dir blocks delete (never deletes arbitrary helpers).
    extra = project.root / "workflow/analysis_scripts/B/notes.txt"
    extra.write_text("keep me\n")
    delete_result = project.snakemolt("delete", "B", check=False)
    assert delete_result.returncode == 2 and "unmanaged" in delete_result.stderr.lower()
    assert extra.exists()
    extra.unlink()

    # Delete B (former owner of F's script); F and G keep working.
    project.snakemolt("delete", "B", "--workdir")
    assert not (project.root / "workflow/analysis_scripts/B").exists()
    project.commit("delete B")
    assert project.snakemolt("check").returncode == 0
    assert "Nothing to be done" in project.snakemake("F", "-n").stdout
    project.snakemake("G", "--forceall")
    assert project.read(f"results/G/{TOP_WORDS_OUTPUT}") == "SNAP_V1\n"


def test_t13_reused_child_same_mtime_edit_downstream_params_and_diff(example):
    project = example
    # Add a downstream rule referencing rules.stats_top_words.output and params=rules.stats_top_words.output[0].
    snakefile_text = project.read("workflow/Snakefile")
    snakefile_text = snakefile_text.replace(
        'SM.targets(["results/stats/top_words.tsv"])',
        'SM.targets(["results/downstream/summary.txt"])',
    )
    downstream = (
        '\n#: @summary: Summarize top words\n'
        'rule downstream:\n'
        '    input:\n'
        '        top=rules.stats_top_words.output.top,\n'
        '    output:\n'
        '        summary="results/downstream/summary.txt",\n'
        '    params:\n'
        '        src=rules.stats_top_words.output[0],\n'
        '    shell:\n'
        '        "printf \'%s::\' \'{params.src}\' > {output.summary} && cat {input.top} >> {output.summary}"\n'
    )
    snakefile_text = snakefile_text.replace("SM.finalize()", downstream + "\nSM.finalize()")
    project.write("workflow/Snakefile", snakefile_text)
    project.snakemolt("new", "par")
    project.commit("setup with downstream")

    project.snakemolt("override", "par", "stats_top_words", "--script")
    parent_script = "workflow/analysis_scripts/par/stats_top_words/top_words.py"
    project.write(parent_script, 'open(snakemake.output.top, "w").write("V1\\n")\n')
    project.commit("par script v1")
    project.snakemake("par")

    parent_metadata_before = directory_hashes(project.root / "results/par/.snakemake/metadata")
    parent_output_before = project.read("results/par/results/downstream/summary.txt")
    assert parent_output_before == "results/stats/top_words.tsv::V1\n"

    # Derive child with --copy (reuses parent outputs and metadata).
    project.snakemolt("derive", "par", "kid", "--copy")
    project.commit("derive kid with copy")
    assert "Nothing to be done" in project.snakemake("kid", "-n").stdout

    # Give kid a private script with identical bytes first -> still nothing to do.
    project.snakemolt("override", "kid", "stats_top_words", "--script")
    kid_script = project.root / "workflow/analysis_scripts/kid/stats_top_words/top_words.py"
    script_stat = kid_script.stat()
    # Set mtime strictly older than the output so Snakemake's mtime check will NOT trigger!
    original_timestamp = script_stat.st_mtime - 3600
    os.utime(kid_script, (original_timestamp, original_timestamp))
    assert "Nothing to be done" in project.snakemake("kid", "-n").stdout

    # Edit kid's script at the same path AND restore the exact same old mtime!
    kid_script.write_text('open(snakemake.output.top, "w").write("V2\\n")\n')
    os.utime(kid_script, (original_timestamp, original_timestamp))
    # Even though mtime is unchanged and older than output, Snakemolt invalidates affected job + downstream!
    workflow_result = project.snakemake("kid")
    assert "script content changed" in workflow_result.stderr
    assert project.read("results/kid/results/downstream/summary.txt") == "results/stats/top_words.tsv::V2\n"
    # Parent bytes and metadata are completely untouched.
    assert project.read("results/par/results/downstream/summary.txt") == parent_output_before
    assert directory_hashes(project.root / "results/par/.snakemake/metadata") == parent_metadata_before

    # Live, recorded, and output-based diffs show script differences (owner, path, digest).
    for args in (
        ("diff", "par", "kid"),
        ("diff", "--recorded", "par", "kid"),
        ("diff", "results/par/results/downstream/summary.txt", "results/kid/results/downstream/summary.txt"),
    ):
        command_output = project.snakemolt(*args).stdout
        assert (
            "Scripts (" in command_output
            and "stats_top_words" in command_output
            and "par" in command_output
            and "kid" in command_output
        )

    # Trace shows private script on the writer of top_words.tsv.
    trace_output = project.snakemolt("trace", f"results/kid/{TOP_WORDS_OUTPUT}").stdout
    assert "script: workflow/analysis_scripts/kid/stats_top_words/top_words.py" in trace_output

    # Same-path edit visible between two runs of par (recorded diff vs frozen or same path).
    project.commit("kid v2")
    # Also test changed output path in an override + private script + downstream params reference.
    project.snakemolt("override", "kid", "stats_top_words")
    project.append("workflow/rules/kid.smk", '    output:\n        top="results/stats/custom_top.tsv",\n')
    project.commit("kid custom output path")
    project.snakemake("kid")
    assert project.read("results/kid/results/downstream/summary.txt") == "results/stats/custom_top.tsv::V2\n"

    # Legacy run record lacking `scripts` remains readable with an unknown note (no silent hash comparison).
    record_path = sorted((project.root / "results/par/.runs").glob("*.yaml"))[-1]
    run_record = yamlio.load(record_path)
    run_record.pop("scripts", None)
    run_record.pop("script_fingerprint_version", None)
    record_path.write_text(yamlio.dumps(run_record))
    legacy_record_diff = project.snakemolt("diff", "--recorded", "par", "kid").stdout
    assert "predates script identity records" in legacy_record_diff


def test_t14_full_promotion_with_scripts_and_supersedes_check(example):
    project = example
    project.snakemolt("new", "par")
    project.commit()
    project.snakemolt("derive", "par", "kid")
    project.commit()
    project.snakemolt("override", "kid", "stats_top_words", "--script")
    project.write(
        "workflow/analysis_scripts/kid/stats_top_words/top_words.py",
        'open(snakemake.output.top, "w").write("K\\n")\n',
    )
    project.commit("kid script")

    # Full promotion moves script into par and freezes kid.
    command_output = project.snakemolt("promote", "kid").stdout
    assert "Promoted kid into par; kid is now frozen." in command_output
    assert "Private scripts copied:" in command_output
    assert (project.root / "workflow/analysis_scripts/par/stats_top_words/top_words.py").is_file()
    assert (project.root / "workflow/analysis_scripts/kid/stats_top_words/top_words.py").is_file()
    assert yamlio.load(project.root / "config/kid.yaml")["frozen_from"] == "par"
    project.commit("full promote with script")
    assert project.snakemolt("check").returncode == 0

    # If both parent and child own conflicting scripts, full promotion refuses before modifying anything.
    project.snakemolt("derive", "par", "kid2")
    project.commit()
    project.snakemolt("override", "kid2", "stats_top_words", "--script")
    project.write(
        "workflow/analysis_scripts/kid2/stats_top_words/top_words.py",
        'open(snakemake.output.top, "w").write("K2\\n")\n',
    )
    project.commit("kid2 script")
    before = project.read("workflow/analysis_scripts/par/stats_top_words/top_words.py")
    rejected_promotion = project.snakemolt("promote", "kid2", check=False)
    assert (
        rejected_promotion.returncode == 2
        and "Both par and kid2 define private scripts" in rejected_promotion.stderr
    )
    assert project.read("workflow/analysis_scripts/par/stats_top_words/top_words.py") == before
    assert yamlio.load(project.root / "config/kid2.yaml")["parent"] == "par"

    # @supersedes bypassing an ancestor's version with a private script is flagged by check and runtime.
    project.snakemolt("override", "par", "stats_top_words")
    project.append("workflow/rules/par.smk", "    params:\n        n=3,\n")
    project.commit("par rule override")
    project.snakemolt("derive", "par", "sup")
    project.write(
        "workflow/rules/sup.smk",
        "#: @module: sup\n\n#: @supersedes: stats_top_words_par\n"
        "use rule stats_top_words as stats_top_words_sup with:\n    params:\n        n=1,\n",
    )
    project.commit("sup supersedes par")
    validation_result = project.snakemolt("check", check=False)
    assert validation_result.returncode == 1 and "supersedes" in (
        validation_result.stdout + validation_result.stderr
    )
    workflow_result = project.snakemake("sup", "-n", check=False)
    assert workflow_result.returncode != 0 and "supersedes" in (workflow_result.stdout + workflow_result.stderr)
