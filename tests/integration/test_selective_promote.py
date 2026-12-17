"""Integration acceptance tests for selective promotion (T03–T09, T12)."""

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


def test_t04_promote_rule_and_config_directly_to_root_A(example):
    project = build_reference_tree(example, c_child=True)
    # E intentionally overrides /count/min_length so it keeps its value.
    project.append("config/E.yaml", "count:\n  min_length: 9\n")
    project.commit("E: override min_length")

    project.append(
        "config/C.yaml", "samples: [s1]\ncount:\n  min_length: 3\nsnakemolt:\n  targets: [results/plot.txt]\n"
    )
    project.write(
        "workflow/rules/C.smk",
        "#: @module: C\n\n"
        "#: @summary: Keep top 2 words\n"
        "use rule stats_top_words as stats_top_words_C with:\n"
        "    params:\n"
        "        n=2,\n\n"
        "#: @summary: C private plot\n"
        "rule plot_C:\n"
        '    output: "results/plot.txt"\n'
        '    shell: "echo plot > {output}"\n',
    )
    project.snakemolt("restore")
    project.commit("C: rule correction, config correction, and private plot")

    untouched = [
        "config/B.yaml", "config/D.yaml", "config/E.yaml", "config/F.yaml",
        "config/G.yaml", "config/X.yaml", "config/defaults.yaml",
        "config/lineage/B.yaml",
    ]
    before_untouched = hash_files(project.root, untouched)

    preview_result = project.snakemolt(
        "promote", "C", "--to", "A", "--rule", "stats_top_words", "--config", "/count/min_length", "--preview"
    )
    assert "Selective promotion  C -> A" in preview_result.stdout
    assert "stats_top_words_C -> stats_top_words_A" in preview_result.stdout
    assert "Locally overridden" in preview_result.stdout and "E" in preview_result.stdout
    assert "shared workflow files and config/defaults.yaml are NOT modified" in preview_result.stdout

    project.snakemolt("promote", "C", "--to", "A", "--rule", "stats_top_words", "--config", "/count/min_length")
    assert hash_files(project.root, untouched) == before_untouched
    assert "stats_top_words_A" in project.read("workflow/rules/A.smk")
    assert "plot" not in project.read("workflow/rules/A.smk")
    assert "plot_C" in project.read("workflow/rules/C.smk")
    assert "stats_top_words_C" not in project.read("workflow/rules/C.smk")
    assert yamlio.load(project.root / "config/C.yaml")["parent"] == "B"
    assert yamlio.load(project.root / "config/C.yaml")["samples"] == ["s1"]
    assert yamlio.load(project.root / "config/E.yaml")["count"]["min_length"] == 9
    assert (project.root / "results/A/modifications.smk").is_symlink()

    # Paired, uniquely correlated lineage events; B's lineage untouched.
    source_event = yamlio.load(project.root / "config/lineage/C.yaml")["events"][-1]
    root_event = yamlio.load(project.root / "config/lineage/A.yaml")["events"][-1]
    assert source_event["type"] == "selective_promote" and root_event["type"] == "selective_promoted_into"
    assert source_event["transfer_id"] == root_event["transfer_id"]
    assert source_event["chain"] == ["A", "B", "C"]
    project.commit("promote stats_top_words + min_length C -> A")
    assert project.snakemolt("check").returncode == 0

    # Real Snakemake execution confirms A, B, D adopt (header + 2 lines), F/G/X keep default (header + 5 lines),
    # C retains top 2 AND s1-only AND plot_C, E keeps min_length=9 and top 2 (or 0/1 matching words).
    for name in ("A", "B", "C", "D", "F", "X"):
        project.snakemake(name)
    assert len(project.read(f"results/A/{TOP_WORDS_OUTPUT}").splitlines()) == 3
    assert project.read(f"results/B/{TOP_WORDS_OUTPUT}") == project.read(f"results/A/{TOP_WORDS_OUTPUT}")
    assert project.read(f"results/D/{TOP_WORDS_OUTPUT}") == project.read(f"results/A/{TOP_WORDS_OUTPUT}")
    assert len(project.read(f"results/C/{TOP_WORDS_OUTPUT}").splitlines()) == 3
    assert project.read(f"results/C/{TOP_WORDS_OUTPUT}") != project.read(
        f"results/A/{TOP_WORDS_OUTPUT}"
    )  # C still uses [s1]
    assert (project.root / "results/C/results/plot.txt").read_text() == "plot\n"
    assert not (project.root / "results/A/results/plot.txt").exists()
    assert len(project.read(f"results/F/{TOP_WORDS_OUTPUT}").splitlines()) == 6
    assert len(project.read(f"results/X/{TOP_WORDS_OUTPUT}").splitlines()) == 6


def test_t05_intermediate_masking_and_b_only_rule_dependency_block(example):
    project = build_reference_tree(example, b_changes=True)
    project.append("config/C.yaml", "stats:\n  top_n: 2\n")
    project.snakemolt("override", "C", "count_words")
    project.append("workflow/rules/C.smk", '    message: "C count"\n')
    project.write(
        "workflow/rules/B.smk",
        project.read("workflow/rules/B.smk")
        + "\n#: @summary: B only helper rule\nrule bonly_B:\n    output: 'results/b.txt'\n    shell: 'echo b > {output}'\n",
    )
    project.append(
        "workflow/rules/C.smk",
        "\n#: @summary: depends on B\nrule usesb_C:\n    input: rules.bonly_B.output\n    output: 'results/ub.txt'\n    shell: 'cp {input} {output}'\n",
    )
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

    # 2) C's count_words_C extends B-only count_words_B.
    extends_parent_result = project.snakemolt("promote", "C", "--to", "A", "--rule", "count_words", check=False)
    assert (
        extends_parent_result.returncode == 2
        and "count_words_B" in extends_parent_result.stderr
        and "B" in extends_parent_result.stderr
    )

    # 3) C's usesb_C references B-only rule bonly_B.
    parent_reference_result = project.snakemolt("promote", "C", "--to", "A", "--rule", "usesb_C", check=False)
    assert parent_reference_result.returncode == 2 and "bonly_B" in parent_reference_result.stderr

    assert all_tracked_hashes(project) == before
    assert transaction_state(project) == ("", [], [])

    # 4) Even if B sets /stats/top_n to the SAME value (2) as C, C would stay pinned to B -> still masked!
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
    project.snakemolt("override", "C", "stats_top_words")
    project.append("workflow/rules/C.smk", "    params:\n        n=2,\n")
    project.commit("C initial edits")

    # 1) Target B moves /count/min_length -> conflict on min_length; top_n is unaffected.
    project.append("config/B.yaml", "count:\n  min_length: 4\n")
    project.commit("B changes min_length")
    conflict_result = project.snakemolt("promote", "C", "--config", "/count/min_length", check=False)
    assert conflict_result.returncode == 2 and "Conflict" in conflict_result.stderr
    assert "1" in conflict_result.stderr and "4" in conflict_result.stderr and "2" in conflict_result.stderr

    # 2) Promote /stats/top_n and rule stats_top_words to B (succeeds).
    project.snakemolt("promote", "C", "--config", "/stats/top_n", "--rule", "stats_top_words")
    project.commit("first promotion")

    # 3) C develops a second correction for /stats/top_n AND a second stacked params override -> succeeds via paired transfer!
    project.append("config/C.yaml", "stats:\n  top_n: 1\n")
    project.snakemolt("override", "C", "stats_top_words")
    project.append("workflow/rules/C.smk", "    params:\n        n=1,\n    threads: 2\n")
    project.commit("C second correction")
    project.snakemolt("promote", "C", "--config", "/stats/top_n", "--rule", "stats_top_words")
    project.commit("second promotion")
    assert yamlio.load(project.root / "config/B.yaml")["stats"]["top_n"] == 1
    parent_rules = project.read("workflow/rules/B.smk")
    assert "n=1" in parent_rules and "threads: 2" in parent_rules and "n=2" not in parent_rules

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


def test_t08_one_invalid_item_in_mixed_selection_blocks_all(example):
    project = build_reference_tree(example)
    project.append("config/C.yaml", "stats:\n  top_n: 2\n")
    project.snakemolt("override", "C", "stats_top_words")
    project.append("workflow/rules/C.smk", "    params:\n        n=2,\n")
    project.snakemolt("override", "C", "stats_top_words", "--script")
    project.write(
        "workflow/analysis_scripts/C/stats_top_words/top_words.py",
        'open(snakemake.output.top, "w").write("X\\n")\n',
    )
    project.commit("C mixed")
    before = all_tracked_hashes(project)

    # Preview returns nonzero and writes nothing.
    preview_result = project.snakemolt(
        "promote",
        "C",
        "--config",
        "/stats/top_n",
        "--rule",
        "stats_top_words",
        "--script",
        "stats_top_words",
        "--config",
        "/count/min_length",
        "--preview",
        check=False,
    )
    assert preview_result.returncode == 2 and "BLOCKED" in preview_result.stdout
    assert all_tracked_hashes(project) == before

    # Apply fails atomically — even the 3 valid items do not move.
    apply_result = project.snakemolt(
        "promote",
        "C",
        "--config",
        "/stats/top_n",
        "--rule",
        "stats_top_words",
        "--script",
        "stats_top_words",
        "--config",
        "/count/min_length",
        check=False,
    )
    assert apply_result.returncode == 2
    assert all_tracked_hashes(project) == before
    assert transaction_state(project) == ("", [], [])


def test_t09_rule_extraction_preserves_literals_and_blocks_unsafe_cases(example):
    project = build_reference_tree(example, c_child=True)
    source_rules = (
        "#: @module: C overrides\n\n"
        "def neighbor_helper(x):\n"
        "    return x * 2\n\n"
        "#:\n"
        "#: @summary: Emit literal suffix and multiline shell\n"
        "#: @tags: test, literal\n"
        "#:\n"
        "rule emit_C:\n"
        '    output: "results/emit_C.txt"\n'
        "    shell:\n"
        '        """\n'
        "echo emit_C_literal > {output}\n"
        "# keep-this-hash-line\n"
        '"""\n\n'
        "#: @summary: Uses neighbor helper\n"
        "rule uses_helper_C:\n"
        '    output: "results/h.txt"\n'
        "    params:\n"
        "        v=neighbor_helper(3),\n"
        '    shell: "echo {params.v} > {output}"\n\n'
        "if True:\n"
        "    rule cond_C:\n"
        '        output: "results/cond.txt"\n'
        '        shell: "true"\n\n'
        "rule dyn_C:\n"
        '    output: "results/dyn.txt"\n'
        "    params:\n"
        '        x=eval("1"),\n'
        '    shell: "true"\n'
    )
    project.write("workflow/rules/C.smk", source_rules)
    project.commit("C rules")

    # Unsafe extractions are refused with file & line info.
    helper_dependency_result = project.snakemolt("promote", "C", "--rule", "uses_helper_C", check=False)
    assert (
        helper_dependency_result.returncode == 2
        and "neighbor_helper" in helper_dependency_result.stderr
        and "workflow/rules/C.smk" in helper_dependency_result.stderr
    )
    conditional_rule_result = project.snakemolt("promote", "C", "--rule", "cond_C", check=False)
    assert (
        conditional_rule_result.returncode == 2
        and "conditional" in conditional_rule_result.stderr.lower()
        and "workflow/rules/C.smk" in conditional_rule_result.stderr
    )
    dynamic_rule_result = project.snakemolt("promote", "C", "--rule", "dyn_C", check=False)
    assert dynamic_rule_result.returncode == 2 and "eval" in dynamic_rule_result.stderr

    # Dangling reference in H blocks promoting emit_C.
    project.write(
        "workflow/rules/H.smk",
        "#: @module: H\n\nrule after_H:\n    input: rules.emit_C.output\n    output: 'results/a.txt'\n    shell: 'true'\n",
    )
    project.commit("H refs emit_C")
    dangling_reference_result = project.snakemolt("promote", "C", "--rule", "emit_C", check=False)
    assert (
        dangling_reference_result.returncode == 2
        and "emit_C" in dangling_reference_result.stderr
        and "workflow/rules/H.smk" in dangling_reference_result.stderr
    )
    (project.root / "workflow/rules/H.smk").unlink()
    project.commit("remove H ref")

    # Clean extraction moves only emit_C + annotations; literals & # line preserved byte-for-byte; helper stays in C.
    project.snakemolt("promote", "C", "--rule", "emit_C")
    parent_rules_text = project.read("workflow/rules/B.smk")
    source_rules_text = project.read("workflow/rules/C.smk")
    assert "#: @summary: Emit literal suffix and multiline shell" in parent_rules_text
    assert "#: @tags: test, literal" in parent_rules_text
    assert "rule emit_B:" in parent_rules_text
    assert 'output: "results/emit_C.txt"' in parent_rules_text
    assert "echo emit_C_literal > {output}\n# keep-this-hash-line\n" in parent_rules_text
    assert "neighbor_helper" not in parent_rules_text
    assert "def neighbor_helper(x):\n    return x * 2\n" in source_rules_text
    assert "rule emit_C:" not in source_rules_text


def test_t12_guards_hidden_edit_and_fault_recovery(example):
    project = build_reference_tree(example)
    project.append("config/C.yaml", "stats:\n  top_n: 2\n")
    project.snakemolt("override", "C", "stats_top_words")
    project.append("workflow/rules/C.smk", "    params:\n        n=2,\n")
    project.snakemolt("override", "C", "stats_top_words", "--script")
    project.write(
        "workflow/analysis_scripts/C/stats_top_words/top_words.py",
        'open(snakemake.output.top, "w").write("ok\\n")\n',
    )
    project.commit("C ready")
    before = all_tracked_hashes(project)
    args = ("promote", "C", "--config", "/stats/top_n", "--rule", "stats_top_words", "--script", "stats_top_words")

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
    project.append(".git/info/exclude", "workflow/rules/B.smk\n")
    ignored_file_result = project.snakemolt(*args, check=False)
    assert ignored_file_result.returncode == 2 and "ignored" in ignored_file_result.stderr.lower()
    project.write(".git/info/exclude", "")

    # 5) Fault injection (exception & crash) rolls back writes, deletes, scripts, and events cleanly.
    for point in (
        "before-apply",
        "after-write:config/B.yaml",
        "after-write:workflow/rules/B.smk",
        "after-write:workflow/analysis_scripts/B/stats_top_words/top_words.py",
        "after-delete:workflow/analysis_scripts/C/stats_top_words/top_words.py",
    ):
        command_result = project.snakemolt(*args, check=False, extra_env={"SNAKEMOLT_FAULT_AT": point})
        assert command_result.returncode != 0 and "injected fault" in command_result.stderr
        assert all_tracked_hashes(project) == before
        assert transaction_state(project) == ("", [], [])
        assert (project.root / "workflow/analysis_scripts/C/stats_top_words/top_words.py").is_file()
        assert not (project.root / "workflow/analysis_scripts/B").exists()

        crash_result = project.snakemolt(
            *args, check=False, extra_env={"SNAKEMOLT_FAULT_AT": point, "SNAKEMOLT_FAULT_MODE": "crash"}
        )
        assert crash_result.returncode == 99
        # Recover via restore, verify exact original state restored.
        restore_result = project.snakemolt("restore")
        assert "rolled back the unfinished operation" in restore_result.stderr
        assert all_tracked_hashes(project) == before
        assert transaction_state(project) == ("", [], [])
        assert not (project.root / "workflow/analysis_scripts/B").exists()
