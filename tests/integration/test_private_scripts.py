"""Integration acceptance tests for private managed scripts (T10, T11, T13, T14)."""

import hashlib
import os
import subprocess
import sys

import pytest

from snakemolt import yamlio

from .conftest import Proj, build_reference_tree, hash_files

pytestmark = pytest.mark.integration

TOP = "results/stats/top_words.tsv"
SHARED_SCRIPT = "workflow/modules/stats/workflow/scripts/top_words.py"


def dir_hashes(root) -> dict[str, str]:
    out = {}
    if not root.exists():
        return out
    for p in sorted(root.rglob("*")):
        if p.is_file():
            out[p.relative_to(root).as_posix()] = hashlib.sha256(p.read_bytes()).hexdigest()
    return out


def test_t10_private_script_lifecycle_and_selective_promotion(example):
    p = build_reference_tree(example, c_child=True)
    shared_orig = p.read(SHARED_SCRIPT)

    # B copies shared script and modifies it.
    out_b = p.sm("override", "B", "stats_top_words", "--script").stdout
    assert "workflow/analysis_scripts/B/stats_top_words/top_words.py" in out_b
    assert "left unchanged" in out_b
    b_script = "workflow/analysis_scripts/B/stats_top_words/top_words.py"
    assert not (p.root / b_script).is_symlink()
    assert (p.root / b_script).stat().st_nlink == 1
    assert p.read(b_script) == shared_orig
    # Refuses overwrite.
    assert p.sm("override", "B", "stats_top_words", "--script", check=False).returncode == 2
    p.write(b_script, 'open(snakemake.output.top, "w").write(f"B:{snakemake.params.n}\\n")\n')
    # Refuses C copy while B's script is dirty.
    assert p.sm("override", "C", "stats_top_words", "--script", check=False).returncode == 2
    p.commit("B private script")

    # C copies B's effective private script (not shared!) and modifies it.
    c_script = "workflow/analysis_scripts/C/stats_top_words/top_words.py"
    out_c = p.sm("override", "C", "stats_top_words", "--script").stdout
    assert "from B:" in out_c
    assert p.read(c_script) == p.read(b_script)
    p.write(c_script, 'open(snakemake.output.top, "w").write(f"C_FIX:{snakemake.params.n}\\n")\n')
    p.commit("C private script fix")

    # Intervening B binding blocks C -> A promotion.
    r_mask = p.sm("promote", "C", "--to", "A", "--script", "stats_top_words", check=False)
    assert r_mask.returncode == 2 and "B" in r_mask.stderr and "masked" in r_mask.stderr.lower()

    # Promote C -> B succeeds (note: B has not changed since C copied? Wait: C was derived before B added its script!).
    # So C's derivation baseline for B had shared script, whereas B now has B's private script -> conflict detected!
    r_conf = p.sm("promote", "C", "--to", "B", "--script", "stats_top_words", check=False)
    assert r_conf.returncode == 2 and "Conflict" in r_conf.stderr

    # Now derive C2 AFTER B's private script (clean baseline!), copy and fix script, promote C2 -> B.
    p.sm("derive", "B", "C2")
    p.commit("derive C2")
    p.sm("derive", "C2", "H2")
    p.commit("derive C2 -> H2 after B script")
    p.sm("override", "C2", "stats_top_words", "--script")
    c2_script = "workflow/analysis_scripts/C2/stats_top_words/top_words.py"
    c2_body = 'open(snakemake.output.top, "w").write(f"C2_FIX:{snakemake.params.n}\\n")\n'
    p.write(c2_script, c2_body)
    p.commit("C2 private script fix")

    out_p = p.sm("promote", "C2", "--to", "B", "--script", "stats_top_words").stdout
    assert "Selectively promoted 1 item(s) from C2 into B" in out_p
    assert p.read(b_script) == c2_body
    assert not (p.root / "workflow/analysis_scripts/C2").exists()
    assert p.read(SHARED_SCRIPT) == shared_orig
    assert yamlio.load(p.root / "config/C2.yaml")["parent"] == "B"
    p.commit("promote C2 script -> B")
    assert p.sm("check").returncode == 0

    for name in ("A", "B", "D", "E", "C2", "H2"):
        p.snakemake(name)
    assert p.read(f"results/B/{TOP}") == "C2_FIX:5\n"
    assert p.read(f"results/D/{TOP}") == "C2_FIX:5\n"
    assert p.read(f"results/C2/{TOP}") == "C2_FIX:5\n"
    assert p.read(f"results/H2/{TOP}") == "C2_FIX:5\n"
    assert p.read(f"results/A/{TOP}").startswith("word\tcount\n")
    assert p.read(f"results/E/{TOP}") == p.read(f"results/A/{TOP}")

    # Promoting E's script to root A never modifies the shared module script!
    p.sm("override", "E", "stats_top_words", "--script")
    e_script = "workflow/analysis_scripts/E/stats_top_words/top_words.py"
    p.write(e_script, 'open(snakemake.output.top, "w").write("ROOT_FIX\\n")\n')
    p.commit("E script")
    p.sm("promote", "E", "--to", "A", "--script", "stats_top_words")
    assert p.read(SHARED_SCRIPT) == shared_orig
    assert (p.root / "workflow/analysis_scripts/A/stats_top_words/top_words.py").is_file()
    assert not (p.root / "workflow/analysis_scripts/E").exists()
    p.commit("promote E script -> A")
    p.snakemake("A")
    p.snakemake("X")
    assert p.read(f"results/A/{TOP}") == "ROOT_FIX\n"
    assert p.read(f"results/X/{TOP}").startswith("word\tcount\n")  # independent root unaffected!


def test_t11_freeze_materializes_inherited_script_and_delete_safety(example):
    p = example
    p.sm("new", "A")
    p.commit()
    p.sm("derive", "A", "B")
    p.commit()
    p.sm("override", "B", "stats_top_words", "--script")
    b_script = "workflow/analysis_scripts/B/stats_top_words/top_words.py"
    p.write(b_script, 'open(snakemake.output.top, "w").write("SNAP_V1\\n")\n')
    p.commit("B script v1")

    p.sm("derive", "B", "F")
    p.commit()
    out = p.sm("freeze", "F").stdout
    assert "copied private scripts" in out
    f_script = "workflow/analysis_scripts/F/stats_top_words/top_words.py"
    assert p.read(f_script) == 'open(snakemake.output.top, "w").write("SNAP_V1\\n")\n'
    assert not (p.root / f_script).is_symlink()
    p.commit("freeze F")

    # Modify B's script and derive G from F.
    p.write(b_script, 'open(snakemake.output.top, "w").write("B_V2\\n")\n')
    p.sm("derive", "F", "G")
    p.commit("B v2, derive G")
    for name in ("B", "F", "G"):
        p.snakemake(name)
    assert p.read(f"results/B/{TOP}") == "B_V2\n"
    assert p.read(f"results/F/{TOP}") == "SNAP_V1\n"
    assert p.read(f"results/G/{TOP}") == "SNAP_V1\n"

    # Unmanaged helper under B's managed dir blocks delete (never deletes arbitrary helpers).
    extra = p.root / "workflow/analysis_scripts/B/notes.txt"
    extra.write_text("keep me\n")
    r_del = p.sm("delete", "B", check=False)
    assert r_del.returncode == 2 and "unmanaged" in r_del.stderr.lower()
    assert extra.exists()
    extra.unlink()

    # Delete B (former owner of F's script); F and G keep working.
    p.sm("delete", "B", "--workdir")
    assert not (p.root / "workflow/analysis_scripts/B").exists()
    p.commit("delete B")
    assert p.sm("check").returncode == 0
    assert "Nothing to be done" in p.snakemake("F", "-n").stdout
    p.snakemake("G", "--forceall")
    assert p.read(f"results/G/{TOP}") == "SNAP_V1\n"


def test_t13_reused_child_same_mtime_edit_downstream_params_and_diff(example):
    p = example
    # Add a downstream rule referencing rules.stats_top_words.output and params=rules.stats_top_words.output[0].
    sf = p.read("workflow/Snakefile")
    sf = sf.replace(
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
    sf = sf.replace("SM.finalize()", downstream + "\nSM.finalize()")
    p.write("workflow/Snakefile", sf)
    p.sm("new", "par")
    p.commit("setup with downstream")

    p.sm("override", "par", "stats_top_words", "--script")
    par_script = "workflow/analysis_scripts/par/stats_top_words/top_words.py"
    p.write(par_script, 'open(snakemake.output.top, "w").write("V1\\n")\n')
    p.commit("par script v1")
    p.snakemake("par")

    par_meta_before = dir_hashes(p.root / "results/par/.snakemake/metadata")
    par_out_before = p.read("results/par/results/downstream/summary.txt")
    assert par_out_before == "results/stats/top_words.tsv::V1\n"

    # Derive child with --copy (reuses parent outputs and metadata).
    p.sm("derive", "par", "kid", "--copy")
    p.commit("derive kid with copy")
    assert "Nothing to be done" in p.snakemake("kid", "-n").stdout

    # Give kid a private script with identical bytes first -> still nothing to do.
    p.sm("override", "kid", "stats_top_words", "--script")
    kid_script = p.root / "workflow/analysis_scripts/kid/stats_top_words/top_words.py"
    st = kid_script.stat()
    # Set mtime strictly older than the output so Snakemake's mtime check will NOT trigger!
    old_ts = st.st_mtime - 3600
    os.utime(kid_script, (old_ts, old_ts))
    assert "Nothing to be done" in p.snakemake("kid", "-n").stdout

    # Edit kid's script at the same path AND restore the exact same old mtime!
    kid_script.write_text('open(snakemake.output.top, "w").write("V2\\n")\n')
    os.utime(kid_script, (old_ts, old_ts))
    # Even though mtime is unchanged and older than output, Snakemolt invalidates affected job + downstream!
    r_run = p.snakemake("kid")
    assert "script content changed" in r_run.stderr
    assert p.read("results/kid/results/downstream/summary.txt") == "results/stats/top_words.tsv::V2\n"
    # Parent bytes and metadata are completely untouched.
    assert p.read("results/par/results/downstream/summary.txt") == par_out_before
    assert dir_hashes(p.root / "results/par/.snakemake/metadata") == par_meta_before

    # Live, recorded, and output-based diffs show script differences (owner, path, digest).
    for args in (
        ("diff", "par", "kid"),
        ("diff", "--recorded", "par", "kid"),
        ("diff", "results/par/results/downstream/summary.txt", "results/kid/results/downstream/summary.txt"),
    ):
        out = p.sm(*args).stdout
        assert "Scripts (" in out and "stats_top_words" in out and "par" in out and "kid" in out

    # Trace shows private script on the writer of top_words.tsv.
    tr = p.sm("trace", f"results/kid/{TOP}").stdout
    assert "script: workflow/analysis_scripts/kid/stats_top_words/top_words.py" in tr

    # Same-path edit visible between two runs of par (recorded diff vs frozen or same path).
    p.commit("kid v2")
    # Also test changed output path in an override + private script + downstream params reference.
    p.sm("override", "kid", "stats_top_words")
    p.append("workflow/rules/kid.smk", '    output:\n        top="results/stats/custom_top.tsv",\n')
    p.commit("kid custom output path")
    p.snakemake("kid")
    assert p.read("results/kid/results/downstream/summary.txt") == "results/stats/custom_top.tsv::V2\n"

    # Legacy run record lacking `scripts` remains readable with an unknown note (no silent hash comparison).
    rec_path = sorted((p.root / "results/par/.runs").glob("*.yaml"))[-1]
    rec = yamlio.load(rec_path)
    rec.pop("scripts", None)
    rec.pop("script_fingerprint_version", None)
    rec_path.write_text(yamlio.dumps(rec))
    out_leg = p.sm("diff", "--recorded", "par", "kid").stdout
    assert "predates script identity records" in out_leg


def test_t14_full_promotion_with_scripts_and_supersedes_check(example):
    p = example
    p.sm("new", "par")
    p.commit()
    p.sm("derive", "par", "kid")
    p.commit()
    p.sm("override", "kid", "stats_top_words", "--script")
    p.write("workflow/analysis_scripts/kid/stats_top_words/top_words.py", 'open(snakemake.output.top, "w").write("K\\n")\n')
    p.commit("kid script")

    # Full promotion moves script into par and freezes kid.
    out = p.sm("promote", "kid").stdout
    assert "Promoted kid into par; kid is now frozen." in out
    assert "Private scripts copied:" in out
    assert (p.root / "workflow/analysis_scripts/par/stats_top_words/top_words.py").is_file()
    assert (p.root / "workflow/analysis_scripts/kid/stats_top_words/top_words.py").is_file()
    assert yamlio.load(p.root / "config/kid.yaml")["frozen_from"] == "par"
    p.commit("full promote with script")
    assert p.sm("check").returncode == 0

    # If both parent and child own conflicting scripts, full promotion refuses before modifying anything.
    p.sm("derive", "par", "kid2")
    p.commit()
    p.sm("override", "kid2", "stats_top_words", "--script")
    p.write("workflow/analysis_scripts/kid2/stats_top_words/top_words.py", 'open(snakemake.output.top, "w").write("K2\\n")\n')
    p.commit("kid2 script")
    before = p.read("workflow/analysis_scripts/par/stats_top_words/top_words.py")
    r_bad = p.sm("promote", "kid2", check=False)
    assert r_bad.returncode == 2 and "Both par and kid2 define private scripts" in r_bad.stderr
    assert p.read("workflow/analysis_scripts/par/stats_top_words/top_words.py") == before
    assert yamlio.load(p.root / "config/kid2.yaml")["parent"] == "par"

    # @supersedes bypassing an ancestor's version with a private script is flagged by check and runtime.
    p.sm("override", "par", "stats_top_words")
    p.append("workflow/rules/par.smk", "    params:\n        n=3,\n")
    p.commit("par rule override")
    p.sm("derive", "par", "sup")
    p.write(
        "workflow/rules/sup.smk",
        "#: @module: sup\n\n#: @supersedes: stats_top_words_par\n"
        "use rule stats_top_words as stats_top_words_sup with:\n    params:\n        n=1,\n",
    )
    p.commit("sup supersedes par")
    r_chk = p.sm("check", check=False)
    assert r_chk.returncode == 1 and "supersedes" in (r_chk.stdout + r_chk.stderr)
    r_run = p.snakemake("sup", "-n", check=False)
    assert r_run.returncode != 0 and "supersedes" in (r_run.stdout + r_run.stderr)
