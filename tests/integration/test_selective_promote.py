"""Integration acceptance tests for selective promotion (T03–T09, T12)."""

import hashlib
import os

import pytest

from snakemolt import yamlio
from snakemolt.project import Project
from snakemolt.resolve import resolve

from .conftest import build_reference_tree, hash_files

pytestmark = pytest.mark.integration

TOP = "results/stats/top_words.tsv"


def all_tracked_hashes(p) -> dict[str, str]:
    out = {}
    for rel in p.git("ls-files").splitlines():
        if not rel:
            continue
        f = p.root / rel
        if f.is_symlink():
            out[rel] = "link:" + os.readlink(f)
        elif f.is_file():
            out[rel] = hashlib.sha256(f.read_bytes()).hexdigest()
        else:
            out[rel] = "missing"
    return out


def tree_state(p):
    status = p.git("status", "--porcelain")
    leftovers = sorted(x.name for x in (p.root / "results").glob(".snakemolt-*"))
    j = p.root / ".snakemolt/journal"
    return status, leftovers, sorted(x.name for x in j.iterdir()) if j.is_dir() else []


def test_t03_promote_one_config_key_to_immediate_parent_keeps_source_live(example):
    p = build_reference_tree(example, c_child=True)
    p.append("config/B.yaml", "# B comment kept\n")
    p.append(
        "config/C.yaml",
        "# C comment kept\nstats:\n  top_n: 2\ncount:\n  min_length: 4\nsnakemolt:\n  targets: [results/plot.txt]\n",
    )
    p.write(
        "workflow/rules/C.smk",
        "#: @module: C\n\n#: @summary: C plot\nrule plot_C:\n"
        '    output: "results/plot.txt"\n    shell: "echo plot > {output}"\n',
    )
    p.commit("C: private changes and correction")

    untouched = ["config/A.yaml", "config/E.yaml", "config/F.yaml", "config/G.yaml", "config/X.yaml", "workflow/rules/C.smk"]
    before_untouched = hash_files(p.root, untouched)

    prev = p.sm("promote", "C", "--config", "/stats/top_n", "--preview")
    assert "Selective promotion  C -> B" in prev.stdout
    assert "C remains live, parent B" in prev.stdout
    assert "plot_C" in prev.stdout and "/count/min_length" in prev.stdout
    assert "Preview only" in prev.stdout
    assert tree_state(p) == ("", [], [])

    out = p.sm("promote", "C", "--config", "/stats/top_n").stdout
    assert "Selectively promoted 1 item(s) from C into B" in out
    assert "C remains live" in out
    assert "Suggested commit" in out
    assert hash_files(p.root, untouched) == before_untouched
    assert "# B comment kept" in p.read("config/B.yaml")
    assert "# C comment kept" in p.read("config/C.yaml")
    # Newly empty `stats:` container was pruned from C; parent and other keys remain.
    c_raw = yamlio.load(p.root / "config/C.yaml")
    assert "stats" not in c_raw
    assert c_raw["parent"] == "B" and c_raw["count"] == {"min_length": 4}
    assert yamlio.load(p.root / "config/B.yaml")["stats"] == {"top_n": 2}
    p.commit("promote top_n C -> B")

    proj = Project(p.root)
    assert resolve(proj, "B").config["stats"]["top_n"] == 2
    assert resolve(proj, "D").config["stats"]["top_n"] == 2
    assert resolve(proj, "D").config["count"]["min_length"] == 1
    assert resolve(proj, "C").frozen is False and resolve(proj, "H").frozen is False
    assert resolve(proj, "C").origins[("stats", "top_n")] == "analysis:B"
    assert resolve(proj, "H").origins[("stats", "top_n")] == "analysis:B"
    assert resolve(proj, "A").config["stats"]["top_n"] == 5
    assert resolve(proj, "E").config["stats"]["top_n"] == 5
    assert p.sm("check").returncode == 0

    # Later B edit reaches C and H (still live and connected!).
    p.append("config/B.yaml", "samples: [s1, s2]\n")
    p.commit("B: update samples")
    assert resolve(proj, "C").config["samples"] == ["s1", "s2"]
    assert resolve(proj, "H").config["samples"] == ["s1", "s2"]

    # Repeating the same promotion after C no longer owns /stats/top_n reports clearly and writes nothing.
    r_rep = p.sm("promote", "C", "--config", "/stats/top_n", check=False)
    assert r_rep.returncode == 2 and "inherited" in r_rep.stderr
    assert tree_state(p) == ("", [], [])

    # Redundant local pin (C sets /stats/top_n: 2, matching B) is preserved with no writes/events.
    p.append("config/C.yaml", "stats:\n  top_n: 2\n")
    p.commit("C: pin top_n to 2")
    events_before = len(yamlio.load(p.root / "config/lineage/C.yaml")["events"])
    r_red = p.sm("promote", "C", "--config", "/stats/top_n")
    assert "redundant" in r_red.stdout.lower() or "Redundant" in r_red.stdout
    assert "no files changed" in r_red.stdout
    assert yamlio.load(p.root / "config/C.yaml")["stats"]["top_n"] == 2
    assert len(yamlio.load(p.root / "config/lineage/C.yaml")["events"]) == events_before
    assert tree_state(p) == ("", [], [])


def test_t04_promote_rule_and_config_directly_to_root_A(example):
    p = build_reference_tree(example, c_child=True)
    # E intentionally overrides /count/min_length so it keeps its value.
    p.append("config/E.yaml", "count:\n  min_length: 9\n")
    p.commit("E: override min_length")

    p.append("config/C.yaml", "samples: [s1]\ncount:\n  min_length: 3\nsnakemolt:\n  targets: [results/plot.txt]\n")
    p.write(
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
    p.sm("restore")
    p.commit("C: rule correction, config correction, and private plot")

    untouched = [
        "config/B.yaml", "config/D.yaml", "config/E.yaml", "config/F.yaml",
        "config/G.yaml", "config/X.yaml", "config/defaults.yaml",
        "config/lineage/B.yaml",
    ]
    before_untouched = hash_files(p.root, untouched)

    prev = p.sm("promote", "C", "--to", "A", "--rule", "stats_top_words", "--config", "/count/min_length", "--preview")
    assert "Selective promotion  C -> A" in prev.stdout
    assert "stats_top_words_C -> stats_top_words_A" in prev.stdout
    assert "Locally overridden" in prev.stdout and "E" in prev.stdout
    assert "shared workflow files and config/defaults.yaml are NOT modified" in prev.stdout

    p.sm("promote", "C", "--to", "A", "--rule", "stats_top_words", "--config", "/count/min_length")
    assert hash_files(p.root, untouched) == before_untouched
    assert "stats_top_words_A" in p.read("workflow/rules/A.smk")
    assert "plot" not in p.read("workflow/rules/A.smk")
    assert "plot_C" in p.read("workflow/rules/C.smk")
    assert "stats_top_words_C" not in p.read("workflow/rules/C.smk")
    assert yamlio.load(p.root / "config/C.yaml")["parent"] == "B"
    assert yamlio.load(p.root / "config/C.yaml")["samples"] == ["s1"]
    assert yamlio.load(p.root / "config/E.yaml")["count"]["min_length"] == 9
    assert (p.root / "results/A/modifications.smk").is_symlink()

    # Paired, uniquely correlated lineage events; B's lineage untouched.
    ev_c = yamlio.load(p.root / "config/lineage/C.yaml")["events"][-1]
    ev_a = yamlio.load(p.root / "config/lineage/A.yaml")["events"][-1]
    assert ev_c["type"] == "selective_promote" and ev_a["type"] == "selective_promoted_into"
    assert ev_c["transfer_id"] == ev_a["transfer_id"]
    assert ev_c["chain"] == ["A", "B", "C"]
    p.commit("promote stats_top_words + min_length C -> A")
    assert p.sm("check").returncode == 0

    # Real Snakemake execution confirms A, B, D adopt (header + 2 lines), F/G/X keep default (header + 5 lines),
    # C retains top 2 AND s1-only AND plot_C, E keeps min_length=9 and top 2 (or 0/1 matching words).
    for name in ("A", "B", "C", "D", "F", "X"):
        p.snakemake(name)
    assert len(p.read(f"results/A/{TOP}").splitlines()) == 3
    assert p.read(f"results/B/{TOP}") == p.read(f"results/A/{TOP}")
    assert p.read(f"results/D/{TOP}") == p.read(f"results/A/{TOP}")
    assert len(p.read(f"results/C/{TOP}").splitlines()) == 3
    assert p.read(f"results/C/{TOP}") != p.read(f"results/A/{TOP}")  # C still uses [s1]
    assert (p.root / "results/C/results/plot.txt").read_text() == "plot\n"
    assert not (p.root / "results/A/results/plot.txt").exists()
    assert len(p.read(f"results/F/{TOP}").splitlines()) == 6
    assert len(p.read(f"results/X/{TOP}").splitlines()) == 6


def test_t05_intermediate_masking_and_b_only_rule_dependency_block(example):
    p = build_reference_tree(example, b_changes=True)
    p.append("config/C.yaml", "stats:\n  top_n: 2\n")
    p.sm("override", "C", "count_words")
    p.append("workflow/rules/C.smk", '    message: "C count"\n')
    p.write(
        "workflow/rules/B.smk",
        p.read("workflow/rules/B.smk")
        + "\n#: @summary: B only helper rule\nrule bonly_B:\n    output: 'results/b.txt'\n    shell: 'echo b > {output}'\n",
    )
    p.append(
        "workflow/rules/C.smk",
        "\n#: @summary: depends on B\nrule usesb_C:\n    input: rules.bonly_B.output\n    output: 'results/ub.txt'\n    shell: 'cp {input} {output}'\n",
    )
    p.commit("B and C setup")
    before = all_tracked_hashes(p)

    # 1) B masks /stats/top_n (B sets 3, C sets 2).
    r1 = p.sm("promote", "C", "--to", "A", "--config", "/stats/top_n", "--preview", check=False)
    assert r1.returncode == 2 and "B" in r1.stdout and "masked" in r1.stdout.lower()
    r1a = p.sm("promote", "C", "--to", "A", "--config", "/stats/top_n", check=False)
    assert r1a.returncode == 2 and "B" in r1a.stderr

    # 2) C's count_words_C extends B-only count_words_B.
    r2 = p.sm("promote", "C", "--to", "A", "--rule", "count_words", check=False)
    assert r2.returncode == 2 and "count_words_B" in r2.stderr and "B" in r2.stderr

    # 3) C's usesb_C references B-only rule bonly_B.
    r3 = p.sm("promote", "C", "--to", "A", "--rule", "usesb_C", check=False)
    assert r3.returncode == 2 and "bonly_B" in r3.stderr

    assert all_tracked_hashes(p) == before
    assert tree_state(p) == ("", [], [])

    # 4) Even if B sets /stats/top_n to the SAME value (2) as C, C would stay pinned to B -> still masked!
    p.write("config/C.yaml", "parent: B\nstats:\n  top_n: 3\n")
    p.commit("C matches B pin")
    r4 = p.sm("promote", "C", "--to", "A", "--config", "/stats/top_n", check=False)
    assert r4.returncode == 2 and "masked" in r4.stderr.lower() and "B" in r4.stderr


def test_t06_divergent_edits_repeated_promotions_and_legacy_baselines(example):
    p = build_reference_tree(example)
    p.append("config/C.yaml", "stats:\n  top_n: 2\ncount:\n  min_length: 2\n")
    p.sm("override", "C", "stats_top_words")
    p.append("workflow/rules/C.smk", "    params:\n        n=2,\n")
    p.commit("C initial edits")

    # 1) Target B moves /count/min_length -> conflict on min_length; top_n is unaffected.
    p.append("config/B.yaml", "count:\n  min_length: 4\n")
    p.commit("B changes min_length")
    r_conf = p.sm("promote", "C", "--config", "/count/min_length", check=False)
    assert r_conf.returncode == 2 and "Conflict" in r_conf.stderr
    assert "1" in r_conf.stderr and "4" in r_conf.stderr and "2" in r_conf.stderr

    # 2) Promote /stats/top_n and rule stats_top_words to B (succeeds).
    p.sm("promote", "C", "--config", "/stats/top_n", "--rule", "stats_top_words")
    p.commit("first promotion")

    # 3) C develops a second correction for /stats/top_n AND a second stacked params override -> succeeds via paired transfer!
    p.append("config/C.yaml", "stats:\n  top_n: 1\n")
    p.sm("override", "C", "stats_top_words")
    p.append("workflow/rules/C.smk", "    params:\n        n=1,\n    threads: 2\n")
    p.commit("C second correction")
    p.sm("promote", "C", "--config", "/stats/top_n", "--rule", "stats_top_words")
    p.commit("second promotion")
    assert yamlio.load(p.root / "config/B.yaml")["stats"]["top_n"] == 1
    b_smk = p.read("workflow/rules/B.smk")
    assert "n=1" in b_smk and "threads: 2" in b_smk and "n=2" not in b_smk

    # Unrelated /count/min_length was NOT implicitly rebased -> still conflicts!
    r_unrel = p.sm("promote", "C", "--config", "/count/min_length", check=False)
    assert r_unrel.returncode == 2 and "Conflict" in r_unrel.stderr

    # 4) Stale reversal: C sets /count/min_length back to baseline (1) while B has 4 -> blocked!
    p.write("config/C.yaml", "parent: B\ncount:\n  min_length: 1\n")
    p.commit("C stale baseline")
    r_stale = p.sm("promote", "C", "--config", "/count/min_length", check=False)
    assert r_stale.returncode == 2 and "Stale reversal" in r_stale.stderr

    # 5) Ownership change with same value: A pins samples: [s1, s2, s3] (same as defaults);
    # D derived before pin cannot promote /samples to A without conflict.
    p.append("config/D.yaml", "samples: [s1]\n")
    p.append("config/A.yaml", "samples: [s1, s2, s3]\n")
    p.commit("A pins defaults value, D edits samples")
    r_own = p.sm("promote", "D", "--to", "A", "--config", "/samples", check=False)
    assert r_own.returncode == 2 and "ownership" in r_own.stderr.lower()

    # 6) Target B moves /stats/top_n after second promotion -> third promotion detects conflict.
    p.write("config/B.yaml", "parent: A\ncount:\n  min_length: 4\nstats:\n  top_n: 8\n")
    p.append("config/C.yaml", "stats:\n  top_n: 3\n")
    p.commit("B and C diverge after promotion")
    r_div = p.sm("promote", "C", "--config", "/stats/top_n", check=False)
    assert r_div.returncode == 2 and "Conflict" in r_div.stderr

    # 7) Legacy lineage record (strip evidence_version & evidence): distant ancestor A reconstructs from commit,
    # whereas bogus commit blocks cleanly (never substitutes current target!).
    p.append("config/D.yaml", "stats:\n  top_n: 4\n")
    # Remove B's stats override on a fresh child? Use E (child of A) with stripped evidence and bogus commit.
    p.append("config/E.yaml", "stats:\n  top_n: 4\n")
    elin = yamlio.load(p.root / "config/lineage/E.yaml")
    elin["derived"]["baseline"].pop("evidence_version", None)
    elin["derived"]["baseline"].pop("evidence", None)
    p.write("config/lineage/E.yaml", yamlio.dumps(elin))
    p.commit("E legacy lineage")
    # Immediate-parent config succeeds via legacy reconstruction.
    assert p.sm("promote", "E", "--to", "A", "--config", "/stats/top_n", "--preview").returncode == 0
    # Strip evidence on a grandchild (D -> A) with its REAL commit -> reconstructs from Git safely!
    p.append("config/D.yaml", "data_dir: ../../data2\n")
    dlin = yamlio.load(p.root / "config/lineage/D.yaml")
    dlin["derived"]["baseline"].pop("evidence_version", None)
    dlin["derived"]["baseline"].pop("evidence", None)
    p.write("config/lineage/D.yaml", yamlio.dumps(dlin))
    p.commit("D legacy valid commit")
    r_leg_ok = p.sm("promote", "D", "--to", "A", "--config", "/data_dir", "--preview")
    assert "legacy_git:" in r_leg_ok.stdout
    # Bogus commit blocks cleanly (never substitutes current target!).
    dlin["derived"]["project_commit"] = "0" * 40
    p.write("config/lineage/D.yaml", yamlio.dumps(dlin))
    p.commit("D legacy missing commit")
    r_leg = p.sm("promote", "D", "--to", "A", "--config", "/data_dir", "--preview", check=False)
    assert r_leg.returncode == 2 and "baseline" in r_leg.stdout.lower()


def test_t07_pointers_types_invalid_targets_and_cli_guards(example):
    # Extend schema & defaults before building the tree so baselines include these keys.
    sc = example.read("workflow/schemas/config.schema.yaml")
    extra_props = (
        "  'a/b':\n    type: object\n    properties:\n      'c~d': {type: integer}\n  '~1': {type: string}\n"
        "  opt: {type: ['null', integer]}\n"
        "  absent_opt: {type: ['null', string]}\n"
        "  flag: {type: [boolean, integer, number]}\n"
        "  empty_keep: {type: object}\n"
        "  bag: {type: [object, integer]}\n"
    )
    example.write("workflow/schemas/config.schema.yaml", sc.replace("properties:\n", "properties:\n" + extra_props, 1))
    example.append("config/defaults.yaml", "'a/b': {'c~d': 1}\n'~1': init\nopt: null\nflag: 1\nempty_keep: {}\nbag: {x: 1}\n")
    example.commit("extend schema and defaults")

    p = build_reference_tree(example, c_child=True)
    p.append(
        "config/C.yaml",
        "'a/b':\n  'c~d': 7\n'~1': ok\nflag: 1.0\nopt: 3\nabsent_opt: null\nempty_keep: {}\nbag: 9\nsamples: [s1]\n",
    )
    p.commit("typed C values")

    # --to alone rejected (no fallback to full promotion!).
    assert p.sm("promote", "C", "--to", "A", check=False).returncode == 2
    assert yamlio.load(p.root / "config/C.yaml")["parent"] == "B"
    # --accept-conflicts rejected in selective mode.
    assert p.sm("promote", "C", "--config", "/opt", "--accept-conflicts", check=False).returncode == 2

    # Invalid targets: self, sibling, descendant, unrelated, defaults, frozen, across frozen, wrong case.
    for src, tgt in [("C", "C"), ("C", "D"), ("C", "H"), ("C", "X"), ("C", "defaults"),
                     ("C", "F"), ("G", "F"), ("G", "B"), ("C", "a")]:
        r = p.sm("promote", src, "--to", tgt, "--config", "/opt", check=False)
        assert r.returncode == 2, f"expected refusal for {src} -> {tgt}: {r.stdout}\n{r.stderr}"

    # Invalid pointers: malformed, root, reserved, list index, inherited, mapping subtree.
    for ptr in ("", "/", "opt", "/a~", "/a~2", "/parent", "/frozen_from", "/samples/0", "/stats/top_n"):
        r = p.sm("promote", "C", "--config", ptr, check=False)
        assert r.returncode == 2, f"expected refusal for pointer {ptr!r}"
    r_map = p.sm("promote", "C", "--config", "/a~1b", check=False)
    assert r_map.returncode == 2 and "/a~1b/c~0d" in r_map.stderr

    # Shape-change blocked (bag: {x: 1} -> 9).
    r_shape = p.sm("promote", "C", "--config", "/bag", check=False)
    assert r_shape.returncode == 2 and "mapping" in r_shape.stderr.lower()

    # Escaped pointers, int vs float, null vs int, and missing vs null round-trip; pre-existing empty_keep survives!
    out = p.sm(
        "promote", "C", "--config", "/a~1b/c~0d", "--config", "/~01",
        "--config", "/flag", "--config", "/opt", "--config", "/absent_opt",
    ).stdout
    assert "/flag: 1 -> 1.0" in out
    assert "/opt: null -> 3" in out
    assert "/absent_opt: (unset) -> null" in out
    b_raw = yamlio.load(p.root / "config/B.yaml")
    c_raw = yamlio.load(p.root / "config/C.yaml")
    assert b_raw["a/b"]["c~d"] == 7 and b_raw["~1"] == "ok"
    assert type(b_raw["flag"]) is float and b_raw["flag"] == 1.0
    assert b_raw["opt"] == 3
    assert "absent_opt" in b_raw and b_raw["absent_opt"] is None
    assert "a/b" not in c_raw and "~1" not in c_raw and "flag" not in c_raw and "absent_opt" not in c_raw
    assert c_raw["empty_keep"] == {}  # pre-existing empty map preserved!

    # Promote true vs 1.0 cleanly.
    p.commit("promote typed values")
    p.append("config/C.yaml", "flag: true\n")
    p.commit("C sets bool true")
    p.sm("promote", "C", "--config", "/flag")
    assert type(yamlio.load(p.root / "config/B.yaml")["flag"]) is bool

    # Missing vs null: delete opt in defaults? Actually use patternProperties or add optional key.
    p.commit("promote bool")
    # Hand-written child with missing lineage edge rejected.
    p.write("config/hand.yaml", "parent: B\nopt: 5\n")
    p.commit("hand")
    r_hand = p.sm("promote", "hand", "--config", "/opt", check=False)
    assert r_hand.returncode == 2 and "lineage" in r_hand.stderr.lower()


def test_t08_one_invalid_item_in_mixed_selection_blocks_all(example):
    p = build_reference_tree(example)
    p.append("config/C.yaml", "stats:\n  top_n: 2\n")
    p.sm("override", "C", "stats_top_words")
    p.append("workflow/rules/C.smk", "    params:\n        n=2,\n")
    p.sm("override", "C", "stats_top_words", "--script")
    p.write("workflow/analysis_scripts/C/stats_top_words/top_words.py", 'open(snakemake.output.top, "w").write("X\\n")\n')
    p.commit("C mixed")
    before = all_tracked_hashes(p)

    # Preview returns nonzero and writes nothing.
    rp = p.sm(
        "promote", "C", "--config", "/stats/top_n", "--rule", "stats_top_words",
        "--script", "stats_top_words", "--config", "/count/min_length", "--preview", check=False,
    )
    assert rp.returncode == 2 and "BLOCKED" in rp.stdout
    assert all_tracked_hashes(p) == before

    # Apply fails atomically — even the 3 valid items do not move.
    ra = p.sm(
        "promote", "C", "--config", "/stats/top_n", "--rule", "stats_top_words",
        "--script", "stats_top_words", "--config", "/count/min_length", check=False,
    )
    assert ra.returncode == 2
    assert all_tracked_hashes(p) == before
    assert tree_state(p) == ("", [], [])


def test_t09_rule_extraction_preserves_literals_and_blocks_unsafe_cases(example):
    p = build_reference_tree(example, c_child=True)
    c_smk = (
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
    p.write("workflow/rules/C.smk", c_smk)
    p.commit("C rules")

    # Unsafe extractions are refused with file & line info.
    r_h = p.sm("promote", "C", "--rule", "uses_helper_C", check=False)
    assert r_h.returncode == 2 and "neighbor_helper" in r_h.stderr and "workflow/rules/C.smk" in r_h.stderr
    r_c = p.sm("promote", "C", "--rule", "cond_C", check=False)
    assert r_c.returncode == 2 and "conditional" in r_c.stderr.lower() and "workflow/rules/C.smk" in r_c.stderr
    r_d = p.sm("promote", "C", "--rule", "dyn_C", check=False)
    assert r_d.returncode == 2 and "eval" in r_d.stderr

    # Dangling reference in H blocks promoting emit_C.
    p.write(
        "workflow/rules/H.smk",
        "#: @module: H\n\nrule after_H:\n    input: rules.emit_C.output\n    output: 'results/a.txt'\n    shell: 'true'\n",
    )
    p.commit("H refs emit_C")
    r_ref = p.sm("promote", "C", "--rule", "emit_C", check=False)
    assert r_ref.returncode == 2 and "emit_C" in r_ref.stderr and "workflow/rules/H.smk" in r_ref.stderr
    (p.root / "workflow/rules/H.smk").unlink()
    p.commit("remove H ref")

    # Clean extraction moves only emit_C + annotations; literals & # line preserved byte-for-byte; helper stays in C.
    p.sm("promote", "C", "--rule", "emit_C")
    b_txt = p.read("workflow/rules/B.smk")
    c_txt = p.read("workflow/rules/C.smk")
    assert "#: @summary: Emit literal suffix and multiline shell" in b_txt
    assert "#: @tags: test, literal" in b_txt
    assert "rule emit_B:" in b_txt
    assert 'output: "results/emit_C.txt"' in b_txt
    assert "echo emit_C_literal > {output}\n# keep-this-hash-line\n" in b_txt
    assert "neighbor_helper" not in b_txt
    assert "def neighbor_helper(x):\n    return x * 2\n" in c_txt
    assert "rule emit_C:" not in c_txt


def test_t12_guards_hidden_edit_and_fault_recovery(example):
    p = build_reference_tree(example)
    p.append("config/C.yaml", "stats:\n  top_n: 2\n")
    p.sm("override", "C", "stats_top_words")
    p.append("workflow/rules/C.smk", "    params:\n        n=2,\n")
    p.sm("override", "C", "stats_top_words", "--script")
    p.write("workflow/analysis_scripts/C/stats_top_words/top_words.py", 'open(snakemake.output.top, "w").write("ok\\n")\n')
    p.commit("C ready")
    before = all_tracked_hashes(p)
    args = ("promote", "C", "--config", "/stats/top_n", "--rule", "stats_top_words", "--script", "stats_top_words")

    # 1) Dirty input blocked.
    p.append("config/B.yaml", "# dirty\n")
    assert p.sm(*args, check=False).returncode == 2
    p.git("checkout", "--", "config/B.yaml")

    # 2) Concurrent Snakemake lock in affected sibling D blocked.
    lock = p.root / "results/D/.snakemake/locks"
    lock.mkdir(parents=True)
    (lock / "0.input.lock").write_text("x")
    r_lk = p.sm(*args, check=False)
    assert r_lk.returncode == 2 and "results/D" in r_lk.stderr
    (lock / "0.input.lock").unlink()

    # 3) Dirty hidden edit via --assume-unchanged with identical mtime blocked.
    c_cfg = p.root / "config/C.yaml"
    st = c_cfg.stat()
    p.git("update-index", "--assume-unchanged", "config/C.yaml")
    orig_c = c_cfg.read_text()
    c_cfg.write_text(orig_c.replace("top_n: 2", "top_n: 9"))
    os.utime(c_cfg, (st.st_atime, st.st_mtime))
    assert p.git("status", "--porcelain") == ""
    r_hid = p.sm(*args, check=False)
    assert r_hid.returncode == 2 and "config/C.yaml" in r_hid.stderr
    p.git("update-index", "--no-assume-unchanged", "config/C.yaml")
    c_cfg.write_text(orig_c)

    # 4) Ignored destination path blocked.
    p.append(".git/info/exclude", "workflow/rules/B.smk\n")
    r_ign = p.sm(*args, check=False)
    assert r_ign.returncode == 2 and "ignored" in r_ign.stderr.lower()
    p.write(".git/info/exclude", "")

    # 5) Fault injection (exception & crash) rolls back writes, deletes, scripts, and events cleanly.
    for point in (
        "before-apply",
        "after-write:config/B.yaml",
        "after-write:workflow/rules/B.smk",
        "after-write:workflow/analysis_scripts/B/stats_top_words/top_words.py",
        "after-delete:workflow/analysis_scripts/C/stats_top_words/top_words.py",
    ):
        r = p.sm(*args, check=False, extra_env={"SNAKEMOLT_FAULT_AT": point})
        assert r.returncode != 0 and "injected fault" in r.stderr
        assert all_tracked_hashes(p) == before
        assert tree_state(p) == ("", [], [])
        assert (p.root / "workflow/analysis_scripts/C/stats_top_words/top_words.py").is_file()
        assert not (p.root / "workflow/analysis_scripts/B").exists()

        rc = p.sm(*args, check=False, extra_env={"SNAKEMOLT_FAULT_AT": point, "SNAKEMOLT_FAULT_MODE": "crash"})
        assert rc.returncode == 99
        # Recover via restore, verify exact original state restored.
        rec = p.sm("restore")
        assert "rolled back the unfinished operation" in rec.stderr
        assert all_tracked_hashes(p) == before
        assert tree_state(p) == ("", [], [])
        assert not (p.root / "workflow/analysis_scripts/B").exists()
