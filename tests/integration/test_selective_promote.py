"""Integration acceptance tests for selective promotion (T03–T08, T12)."""

import hashlib
import os

import pytest

from snakemolt import yamlio
from snakemolt.project import Project
from snakemolt.resolve import resolve

from .conftest import build_reference_tree, hash_files

pytestmark = pytest.mark.integration

TOP_WORDS_OUTPUT = "results/stats/top_words.tsv"


def all_tracked_hashes(project) -> dict[str, str]:
    file_hashes = {}
    for relative_path in project.git("ls-files").splitlines():
        if not relative_path:
            continue
        tracked_file = project.root / relative_path
        if tracked_file.is_symlink():
            file_hashes[relative_path] = "link:" + os.readlink(tracked_file)
        elif tracked_file.is_file():
            file_hashes[relative_path] = hashlib.sha256(tracked_file.read_bytes()).hexdigest()
        else:
            file_hashes[relative_path] = "missing"
    return file_hashes


def transaction_state(project):
    status = project.git("status", "--porcelain")
    leftovers = sorted(entry.name for entry in (project.root / "results").glob(".snakemolt-*"))
    journal_dir = project.root / ".snakemolt/journal"
    return status, leftovers, sorted(entry.name for entry in journal_dir.iterdir()) if journal_dir.is_dir() else []


def test_t03_promote_one_config_key_to_immediate_parent_keeps_source_live(example):
    project = build_reference_tree(example, c_child=True)
    project.append("config/B.yaml", "# B comment kept\n")
    project.append(
        "config/C.yaml",
        "# C comment kept\nstats:\n  top_n: 2\ncount:\n  min_length: 4\nsnakemolt:\n  targets: [results/plot.txt]\n",
    )
    project.write(
        "workflow/rules/C.smk",
        "#: @module: C\n\n#: @summary: C plot\nrule plot_C:\n"
        '    output: "results/plot.txt"\n    shell: "echo plot > {output}"\n',
    )
    project.commit("C: private changes and correction")

    untouched = ["config/A.yaml", "config/E.yaml", "config/F.yaml", "config/G.yaml", "config/X.yaml", "workflow/rules/C.smk"]
    before_untouched = hash_files(project.root, untouched)

    preview_result = project.snakemolt("promote", "C", "--config", "/stats/top_n", "--preview")
    assert "Selective promotion  C -> B" in preview_result.stdout
    assert "C remains live, parent B" in preview_result.stdout
    assert "plot_C" in preview_result.stdout and "/count/min_length" in preview_result.stdout
    assert "Preview only" in preview_result.stdout
    assert transaction_state(project) == ("", [], [])

    command_output = project.snakemolt("promote", "C", "--config", "/stats/top_n").stdout
    assert "Selectively promoted 1 item(s) from C into B" in command_output
    assert "C remains live" in command_output
    assert "Suggested commit" in command_output
    assert hash_files(project.root, untouched) == before_untouched
    assert "# B comment kept" in project.read("config/B.yaml")
    assert "# C comment kept" in project.read("config/C.yaml")
    # Newly empty `stats:` container was pruned from C; parent and other keys remain.
    source_config = yamlio.load(project.root / "config/C.yaml")
    assert "stats" not in source_config
    assert source_config["parent"] == "B" and source_config["count"] == {"min_length": 4}
    assert yamlio.load(project.root / "config/B.yaml")["stats"] == {"top_n": 2}
    project.commit("promote top_n C -> B")

    project_model = Project(project.root)
    assert resolve(project_model, "B").config["stats"]["top_n"] == 2
    assert resolve(project_model, "D").config["stats"]["top_n"] == 2
    assert resolve(project_model, "D").config["count"]["min_length"] == 1
    assert resolve(project_model, "C").frozen is False and resolve(project_model, "H").frozen is False
    assert resolve(project_model, "C").origins[("stats", "top_n")] == "analysis:B"
    assert resolve(project_model, "H").origins[("stats", "top_n")] == "analysis:B"
    assert resolve(project_model, "A").config["stats"]["top_n"] == 5
    assert resolve(project_model, "E").config["stats"]["top_n"] == 5
    assert project.snakemolt("check").returncode == 0

    # Later B edit reaches C and H (still live and connected!).
    project.append("config/B.yaml", "samples: [s1, s2]\n")
    project.commit("B: update samples")
    assert resolve(project_model, "C").config["samples"] == ["s1", "s2"]
    assert resolve(project_model, "H").config["samples"] == ["s1", "s2"]

    # Repeating the same promotion after C no longer owns /stats/top_n reports clearly and writes nothing.
    repeat_result = project.snakemolt("promote", "C", "--config", "/stats/top_n", check=False)
    assert repeat_result.returncode == 2 and "inherited" in repeat_result.stderr
    assert transaction_state(project) == ("", [], [])

    # Redundant local pin (C sets /stats/top_n: 2, matching B) is preserved with no writes/events.
    project.append("config/C.yaml", "stats:\n  top_n: 2\n")
    project.commit("C: pin top_n to 2")
    events_before = len(yamlio.load(project.root / "config/lineage/C.yaml")["events"])
    redundant_result = project.snakemolt("promote", "C", "--config", "/stats/top_n")
    assert "redundant" in redundant_result.stdout.lower() or "Redundant" in redundant_result.stdout
    assert "no files changed" in redundant_result.stdout
    assert yamlio.load(project.root / "config/C.yaml")["stats"]["top_n"] == 2
    assert len(yamlio.load(project.root / "config/lineage/C.yaml")["events"]) == events_before
    assert transaction_state(project) == ("", [], [])


def test_t04_promote_config_directly_to_root_A(example):
    project = build_reference_tree(example, c_child=True)
    # E intentionally overrides /stats/top_n so it keeps its value.
    project.append("config/E.yaml", "stats:\n  top_n: 4\n")
    project.commit("E: override top_n")
    project.append("config/C.yaml", "samples: [s1]\nstats:\n  top_n: 2\n")
    project.snakemolt("override", "C", "count_words")
    project.append("workflow/rules/C.smk", "    params:\n        min_length=3,\n")
    project.snakemolt("restore")
    project.commit("C: correction, sample subset and private rule")

    untouched = [
        "config/B.yaml", "config/D.yaml", "config/E.yaml", "config/F.yaml",
        "config/G.yaml", "config/X.yaml", "config/defaults.yaml",
        "config/lineage/B.yaml", "workflow/rules/C.smk",
    ]
    before_untouched = hash_files(project.root, untouched)
    args = ("promote", "C", "--to", "A", "--config", "/stats/top_n")
    preview_result = project.snakemolt(*args, "--preview")
    assert "Selective promotion  C -> A" in preview_result.stdout
    assert "Locally overridden   E (/stats/top_n)" in preview_result.stdout
    assert "C (now inherits through B)" in preview_result.stdout
    assert "Keep private in C    /samples, count_words_C" in preview_result.stdout

    project.snakemolt(*args)
    assert hash_files(project.root, untouched) == before_untouched
    assert yamlio.load(project.root / "config/C.yaml") == {"parent": "B", "samples": ["s1"]}

    # Paired, uniquely correlated lineage events; B's lineage untouched.
    source_event = yamlio.load(project.root / "config/lineage/C.yaml")["events"][-1]
    root_event = yamlio.load(project.root / "config/lineage/A.yaml")["events"][-1]
    assert source_event["type"] == "selective_promote" and root_event["type"] == "selective_promoted_into"
    assert source_event["transfer_id"] == root_event["transfer_id"]
    assert source_event["chain"] == ["A", "B", "C"]
    project.commit("promote top_n C -> A")
    assert project.snakemolt("check").returncode == 0

    # Real Snakemake execution (header + top_n lines): A and B adopt, C keeps its result, E, F and X keep theirs.
    lines = {}
    for name in ("A", "B", "C", "E", "F", "X"):
        project.snakemake(name)
        lines[name] = len(project.read(f"results/{name}/{TOP_WORDS_OUTPUT}").splitlines())
    assert lines == {"A": 3, "B": 3, "C": 3, "E": 5, "F": 6, "X": 6}


def test_t05_intermediate_masking_blocks(example):
    project = build_reference_tree(example, b_changes=True)
    project.append("config/C.yaml", "stats:\n  top_n: 2\n")
    project.commit("B and C setup")
    before = all_tracked_hashes(project)

    # 1) B masks /stats/top_n (B sets 3, C sets 2).
    masked_preview = project.snakemolt(
        "promote", "C", "--to", "A", "--config", "/stats/top_n", "--preview", check=False
    )
    assert (
        masked_preview.returncode == 2
        and "B" in masked_preview.stdout
        and "masked" in masked_preview.stdout.lower()
    )
    masked_promotion = project.snakemolt("promote", "C", "--to", "A", "--config", "/stats/top_n", check=False)
    assert masked_promotion.returncode == 2 and "B" in masked_promotion.stderr

    assert all_tracked_hashes(project) == before
    assert transaction_state(project) == ("", [], [])

    # 2) Even if B sets /stats/top_n to the SAME value (2) as C, C would stay pinned to B -> still masked!
    project.write("config/C.yaml", "parent: B\nstats:\n  top_n: 3\n")
    project.commit("C matches B pin")
    matching_pin_result = project.snakemolt("promote", "C", "--to", "A", "--config", "/stats/top_n", check=False)
    assert (
        matching_pin_result.returncode == 2
        and "masked" in matching_pin_result.stderr.lower()
        and "B" in matching_pin_result.stderr
    )


def test_t06_divergent_edits_repeated_promotions_and_legacy_baselines(example):
    project = build_reference_tree(example)
    project.append("config/C.yaml", "stats:\n  top_n: 2\ncount:\n  min_length: 2\n")
    project.commit("C initial edits")

    # 1) Target B moves /count/min_length -> conflict on min_length; top_n is unaffected.
    project.append("config/B.yaml", "count:\n  min_length: 4\n")
    project.commit("B changes min_length")
    conflict_result = project.snakemolt("promote", "C", "--config", "/count/min_length", check=False)
    assert conflict_result.returncode == 2 and "Conflict" in conflict_result.stderr
    assert "1" in conflict_result.stderr and "4" in conflict_result.stderr and "2" in conflict_result.stderr

    # 2) Promote /stats/top_n to B (succeeds).
    project.snakemolt("promote", "C", "--config", "/stats/top_n")
    project.commit("first promotion")

    # 3) C develops a second correction for /stats/top_n -> succeeds via paired transfer!
    project.append("config/C.yaml", "stats:\n  top_n: 1\n")
    project.commit("C second correction")
    project.snakemolt("promote", "C", "--config", "/stats/top_n")
    project.commit("second promotion")
    assert yamlio.load(project.root / "config/B.yaml")["stats"]["top_n"] == 1

    # Unrelated /count/min_length was NOT implicitly rebased -> still conflicts!
    unrelated_edit_result = project.snakemolt("promote", "C", "--config", "/count/min_length", check=False)
    assert unrelated_edit_result.returncode == 2 and "Conflict" in unrelated_edit_result.stderr

    # 4) Stale reversal: C sets /count/min_length back to baseline (1) while B has 4 -> blocked!
    project.write("config/C.yaml", "parent: B\ncount:\n  min_length: 1\n")
    project.commit("C stale baseline")
    stale_result = project.snakemolt("promote", "C", "--config", "/count/min_length", check=False)
    assert stale_result.returncode == 2 and "Stale reversal" in stale_result.stderr

    # 5) Ownership change with same value: A pins samples: [s1, s2, s3] (same as defaults);
    # D derived before pin cannot promote /samples to A without conflict.
    project.append("config/D.yaml", "samples: [s1]\n")
    project.append("config/A.yaml", "samples: [s1, s2, s3]\n")
    project.commit("A pins defaults value, D edits samples")
    ownership_result = project.snakemolt("promote", "D", "--to", "A", "--config", "/samples", check=False)
    assert ownership_result.returncode == 2 and "ownership" in ownership_result.stderr.lower()

    # 6) Target B moves /stats/top_n after second promotion -> third promotion detects conflict.
    project.write("config/B.yaml", "parent: A\ncount:\n  min_length: 4\nstats:\n  top_n: 8\n")
    project.append("config/C.yaml", "stats:\n  top_n: 3\n")
    project.commit("B and C diverge after promotion")
    divergent_result = project.snakemolt("promote", "C", "--config", "/stats/top_n", check=False)
    assert divergent_result.returncode == 2 and "Conflict" in divergent_result.stderr

    # 7) Legacy lineage record (strip evidence_version & evidence): distant ancestor A reconstructs from commit,
    # whereas bogus commit blocks cleanly (never substitutes current target!).
    project.append("config/D.yaml", "stats:\n  top_n: 4\n")
    # Remove B's stats override on a fresh child? Use E (child of A) with stripped evidence and bogus commit.
    project.append("config/E.yaml", "stats:\n  top_n: 4\n")
    lineage_e = yamlio.load(project.root / "config/lineage/E.yaml")
    lineage_e["derived"]["baseline"].pop("evidence_version", None)
    lineage_e["derived"]["baseline"].pop("evidence", None)
    project.write("config/lineage/E.yaml", yamlio.dumps(lineage_e))
    project.commit("E legacy lineage")
    # Immediate-parent config succeeds via legacy reconstruction.
    assert project.snakemolt("promote", "E", "--to", "A", "--config", "/stats/top_n", "--preview").returncode == 0
    # Strip evidence on a grandchild (D -> A) with its REAL commit -> reconstructs from Git safely!
    project.append("config/D.yaml", "data_dir: ../../data2\n")
    lineage_d = yamlio.load(project.root / "config/lineage/D.yaml")
    lineage_d["derived"]["baseline"].pop("evidence_version", None)
    lineage_d["derived"]["baseline"].pop("evidence", None)
    project.write("config/lineage/D.yaml", yamlio.dumps(lineage_d))
    project.commit("D legacy valid commit")
    verified_legacy_result = project.snakemolt("promote", "D", "--to", "A", "--config", "/data_dir", "--preview")
    assert "legacy_git:" in verified_legacy_result.stdout
    # Bogus commit blocks cleanly (never substitutes current target!).
    lineage_d["derived"]["project_commit"] = "0" * 40
    project.write("config/lineage/D.yaml", yamlio.dumps(lineage_d))
    project.commit("D legacy missing commit")
    legacy_result = project.snakemolt(
        "promote", "D", "--to", "A", "--config", "/data_dir", "--preview", check=False
    )
    assert legacy_result.returncode == 2 and "baseline" in legacy_result.stdout.lower()


def test_t07_pointers_types_invalid_targets_and_cli_guards(example):
    # Extend schema & defaults before building the tree so baselines include these keys.
    schema_text = example.read("workflow/schemas/config.schema.yaml")
    extra_props = (
        "  'a/b':\n    type: object\n    properties:\n      'c~d': {type: integer}\n  '~1': {type: string}\n"
        "  opt: {type: ['null', integer]}\n"
        "  absent_opt: {type: ['null', string]}\n"
        "  flag: {type: [boolean, integer, number]}\n"
        "  empty_keep: {type: object}\n"
        "  bag: {type: [object, integer]}\n"
    )
    example.write(
        "workflow/schemas/config.schema.yaml",
        schema_text.replace("properties:\n", "properties:\n" + extra_props, 1),
    )
    example.append("config/defaults.yaml", "'a/b': {'c~d': 1}\n'~1': init\nopt: null\nflag: 1\nempty_keep: {}\nbag: {x: 1}\n")
    example.commit("extend schema and defaults")

    project = build_reference_tree(example, c_child=True)
    project.append(
        "config/C.yaml",
        "'a/b':\n  'c~d': 7\n'~1': ok\nflag: 1.0\nopt: 3\nabsent_opt: null\nempty_keep: {}\nbag: 9\nsamples: [s1]\n",
    )
    project.commit("typed C values")

    # --to alone rejected (no fallback to full promotion!).
    assert project.snakemolt("promote", "C", "--to", "A", check=False).returncode == 2
    assert yamlio.load(project.root / "config/C.yaml")["parent"] == "B"
    # Rules and scripts are not selectable: they move with full promotion or by hand.
    for selector in ("--rule", "--script"):
        retired_result = project.snakemolt("promote", "C", selector, "stats_top_words", check=False)
        assert retired_result.returncode == 2 and "unrecognized arguments" in retired_result.stderr
    assert transaction_state(project) == ("", [], [])
    # --accept-conflicts rejected in selective mode.
    assert project.snakemolt("promote", "C", "--config", "/opt", "--accept-conflicts", check=False).returncode == 2

    # Invalid targets: self, sibling, descendant, unrelated, defaults, frozen, across frozen, wrong case.
    for source_analysis, target_analysis in [
        ("C", "C"),
        ("C", "D"),
        ("C", "H"),
        ("C", "X"),
        ("C", "defaults"),
        ("C", "F"),
        ("G", "F"),
        ("G", "B"),
        ("C", "a"),
    ]:
        command_result = project.snakemolt(
            "promote", source_analysis, "--to", target_analysis, "--config", "/opt", check=False
        )
        assert command_result.returncode == 2, (
            f"expected refusal for {source_analysis} -> {target_analysis}: {command_result.stdout}\n{command_result.stderr}"
        )

    # Invalid pointers: malformed, root, reserved, list index, inherited, mapping subtree.
    for config_pointer in ("", "/", "opt", "/a~", "/a~2", "/parent", "/frozen_from", "/samples/0", "/stats/top_n"):
        command_result = project.snakemolt("promote", "C", "--config", config_pointer, check=False)
        assert command_result.returncode == 2, f"expected refusal for pointer {config_pointer!r}"
    mapping_result = project.snakemolt("promote", "C", "--config", "/a~1b", check=False)
    assert mapping_result.returncode == 2 and "/a~1b/c~0d" in mapping_result.stderr

    # Shape-change blocked (bag: {x: 1} -> 9).
    shape_result = project.snakemolt("promote", "C", "--config", "/bag", check=False)
    assert shape_result.returncode == 2 and "mapping" in shape_result.stderr.lower()

    # Escaped pointers, int vs float, null vs int, and missing vs null round-trip; pre-existing empty_keep survives!
    command_output = project.snakemolt(
        "promote",
        "C",
        "--config",
        "/a~1b/c~0d",
        "--config",
        "/~01",
        "--config",
        "/flag",
        "--config",
        "/opt",
        "--config",
        "/absent_opt",
    ).stdout
    assert "/flag: 1 -> 1.0" in command_output
    assert "/opt: null -> 3" in command_output
    assert "/absent_opt: (unset) -> null" in command_output
    parent_config = yamlio.load(project.root / "config/B.yaml")
    source_config = yamlio.load(project.root / "config/C.yaml")
    assert parent_config["a/b"]["c~d"] == 7 and parent_config["~1"] == "ok"
    assert type(parent_config["flag"]) is float and parent_config["flag"] == 1.0
    assert parent_config["opt"] == 3
    assert "absent_opt" in parent_config and parent_config["absent_opt"] is None
    assert (
        "a/b" not in source_config
        and "~1" not in source_config
        and "flag" not in source_config
        and "absent_opt" not in source_config
    )
    assert source_config["empty_keep"] == {}  # pre-existing empty map preserved!

    # Promote true vs 1.0 cleanly.
    project.commit("promote typed values")
    project.append("config/C.yaml", "flag: true\n")
    project.commit("C sets bool true")
    project.snakemolt("promote", "C", "--config", "/flag")
    assert type(yamlio.load(project.root / "config/B.yaml")["flag"]) is bool

    # Missing vs null: delete opt in defaults? Actually use patternProperties or add optional key.
    project.commit("promote bool")
    # Hand-written child with missing lineage edge rejected.
    project.write("config/hand.yaml", "parent: B\nopt: 5\n")
    project.commit("hand")
    manual_analysis_result = project.snakemolt("promote", "hand", "--config", "/opt", check=False)
    assert manual_analysis_result.returncode == 2 and "lineage" in manual_analysis_result.stderr.lower()


def test_t08_one_invalid_item_blocks_all(example):
    project = build_reference_tree(example)
    project.append("config/C.yaml", "stats:\n  top_n: 2\n")
    project.commit("C correction")
    before = all_tracked_hashes(project)
    args = ("promote", "C", "--config", "/stats/top_n", "--config", "/count/min_length")

    # Preview returns nonzero and writes nothing.
    preview_result = project.snakemolt(*args, "--preview", check=False)
    assert preview_result.returncode == 2 and "BLOCKED" in preview_result.stdout
    assert all_tracked_hashes(project) == before

    # Apply fails atomically: the valid item does not move either.
    assert project.snakemolt(*args, check=False).returncode == 2
    assert all_tracked_hashes(project) == before
    assert transaction_state(project) == ("", [], [])


def test_t12_guards_hidden_edit_and_fault_recovery(example):
    project = build_reference_tree(example)
    project.append("config/C.yaml", "stats:\n  top_n: 2\n")
    project.commit("C ready")
    before = all_tracked_hashes(project)
    args = ("promote", "C", "--config", "/stats/top_n")

    # 1) Dirty input blocked.
    project.append("config/B.yaml", "# dirty\n")
    assert project.snakemolt(*args, check=False).returncode == 2
    project.git("checkout", "--", "config/B.yaml")

    # 2) Concurrent Snakemake lock in affected sibling D blocked.
    lock = project.root / "results/D/.snakemake/locks"
    lock.mkdir(parents=True)
    (lock / "0.input.lock").write_text("x")
    lock_result = project.snakemolt(*args, check=False)
    assert lock_result.returncode == 2 and "results/D" in lock_result.stderr
    (lock / "0.input.lock").unlink()

    # 3) Dirty hidden edit via --assume-unchanged with identical mtime blocked.
    source_config_path = project.root / "config/C.yaml"
    config_stat = source_config_path.stat()
    project.git("update-index", "--assume-unchanged", "config/C.yaml")
    original_source_config = source_config_path.read_text()
    source_config_path.write_text(original_source_config.replace("top_n: 2", "top_n: 9"))
    os.utime(source_config_path, (config_stat.st_atime, config_stat.st_mtime))
    assert project.git("status", "--porcelain") == ""
    hidden_edit_result = project.snakemolt(*args, check=False)
    assert hidden_edit_result.returncode == 2 and "config/C.yaml" in hidden_edit_result.stderr
    project.git("update-index", "--no-assume-unchanged", "config/C.yaml")
    source_config_path.write_text(original_source_config)

    # 4) Ignored destination path blocked.
    project.append(".git/info/exclude", "config/lineage/A.yaml\n")  # A, made with 'new', has none yet
    ignored_file_result = project.snakemolt(*args, "--to", "A", check=False)
    assert ignored_file_result.returncode == 2 and "ignored" in ignored_file_result.stderr.lower()
    project.write(".git/info/exclude", "")

    # 5) Fault injection (exception & crash) rolls back both files and both events cleanly.
    for point in (
        "before-apply",
        "after-write:config/B.yaml",
        "after-write:config/C.yaml",
        "after-write:config/lineage/C.yaml",
        "after-write:config/lineage/B.yaml",
    ):
        command_result = project.snakemolt(*args, check=False, extra_env={"SNAKEMOLT_FAULT_AT": point})
        assert command_result.returncode != 0 and "injected fault" in command_result.stderr
        assert all_tracked_hashes(project) == before
        assert transaction_state(project) == ("", [], [])

        crash_result = project.snakemolt(
            *args, check=False, extra_env={"SNAKEMOLT_FAULT_AT": point, "SNAKEMOLT_FAULT_MODE": "crash"}
        )
        assert crash_result.returncode == 99
        # Recover via restore, verify exact original state restored.
        restore_result = project.snakemolt("restore")
        assert "rolled back the unfinished operation" in restore_result.stderr
        assert all_tracked_hashes(project) == before
        assert transaction_state(project) == ("", [], [])
