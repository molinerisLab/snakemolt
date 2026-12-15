import os
import signal
import subprocess
import sys
import time

import pytest

from .conftest import env

pytestmark = pytest.mark.integration

TOP = "results/stats/top_words.tsv"


def test_dirty_submodule_patch_roundtrip_and_inheritance(example, tmp_path):
    p = example
    src = tmp_path / "module"
    src.mkdir()
    p.git("-C", str(src), "init", "-q")
    (src / "script.py").write_text("print('original')\n")
    p.git("-C", str(src), "add", ".")
    p.git("-C", str(src), "commit", "-qm", "module")
    rel = "workflow/modules/extra module"
    p.git("-c", "protocol.file.allow=always", "submodule", "add", "-q", str(src), rel)
    p.sm("new", "base")
    p.commit()
    module = p.root / rel
    script = module / "script.py"
    script.write_bytes(b"print('staged')\r\n")
    p.git("-C", rel, "add", "script.py")
    script.write_bytes(b"print('final')\r\n")
    binary = module / "new file.bin"
    binary.write_bytes(b"\x00\x01\xff\xfe")
    p.snakemake("base")
    record = p.records("base")[0]["git"]["modules"][0]
    assert not p.records("base")[0]["git"]["dirty"]
    assert record["dirty"] and record["path"] == rel
    assert record["untracked"][0]["path"] == "new file.bin"
    assert not record["patch_truncated"]
    tr = p.sm("trace", "results/base/results/stats/top_words.tsv").stdout
    assert "+ uncommitted changes" in tr and f"uncommitted changes in {rel}:" in tr
    p.sm("derive", "base", "kid", "--copy")
    patch = p.root / "results/kid/.runs/inherited" / record["patch"]
    restored = tmp_path / "restored"
    p.git("clone", "-q", str(src), str(restored))
    p.git("-C", str(restored), "checkout", "-q", record["commit"])
    p.git("-C", str(restored), "apply", "--binary", str(patch))
    assert (restored / "script.py").read_bytes() == script.read_bytes()
    assert (restored / binary.name).read_bytes() == binary.read_bytes()


def test_concurrent_runs_claim_only_their_own_jobs(example):
    # Snakemake lets runs with disjoint outputs share a working directory; each run's record
    # claims only outputs of its own jobs, even when another run (with or without hooks)
    # writes during its time window. Inspecting the analysis keeps working meanwhile.
    p = example
    p.append("workflow/rules/count.smk", """
rule slow:
    output: "results/slow.txt"
    shell: "touch ready && while [ ! -f release ]; do sleep 0.1; done && echo slow > {output}"

rule fast:
    output: "results/fast.txt"
    shell: "echo fast > {output}"

rule quiet:
    output: "results/quiet.txt"
    shell: "echo quiet > {output}"
""")
    p.sm("new", "base")
    p.commit()
    wd = p.root / "results/base"
    with (wd / "driver.log").open("w") as log:
        driver = subprocess.Popen([sys.executable, "-m", "snakemake", "-c1", "slow"],
                                  cwd=wd, env=env(), stdout=log, stderr=subprocess.STDOUT)
        try:
            until = time.monotonic() + 30
            while not (wd / "ready").exists() and driver.poll() is None and time.monotonic() < until:
                time.sleep(0.1)
            assert (wd / "ready").exists(), (wd / "driver.log").read_text()
            assert "fast" in p.snakemake("base", "-n", "fast").stdout
            p.sm("run", "base", "-c1", "fast")
            # the slow run is alive: the fast run must not close its record as interrupted
            assert [r["outcome"] for r in p.records("base")] == ["running", "succeeded"]
            p.snakemake("base", "--no-hooks", "quiet")
            assert p.sm("derive", "base", "kid", "--copy", check=False).returncode == 2
        finally:
            (wd / "release").touch()
            driver.wait(timeout=30)
    assert driver.returncode == 0, (wd / "driver.log").read_text()
    assert [[w["path"] for w in r["writers"]] for r in p.records("base")] == [
        ["results/slow.txt"], ["results/fast.txt"]]
    assert all("closed_by" not in r and "planned_outputs" not in r for r in p.records("base"))


def test_killed_run_is_closed_with_its_own_outputs_only(example):
    p = example
    p.append("workflow/rules/count.smk", """
rule slow:
    output: "results/slow.txt"
    shell: "touch ready && while [ ! -f release ]; do sleep 0.1; done && echo slow > {output}"

rule quiet:
    output: "results/quiet.txt"
    shell: "echo quiet > {output}"
""")
    p.sm("new", "base")
    p.commit()
    wd = p.root / "results/base"
    driver = subprocess.Popen([sys.executable, "-m", "snakemake", "-c1", "slow"], cwd=wd, env=env(),
                              stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    try:
        until = time.monotonic() + 30
        while not (wd / "ready").exists() and time.monotonic() < until:
            time.sleep(0.1)
        assert (wd / "ready").exists()
        p.snakemake("base", "--no-hooks", "quiet")  # written in the killed run's window
        driver.kill()
        driver.wait(timeout=30)
        p.snakemake("base", "all")
    finally:
        (wd / "release").touch()
    killed, last = p.records("base")
    assert killed["outcome"] == "interrupted" and killed["closed_by"] == last["id"]
    assert killed["writers"] == [] and "planned_outputs" not in killed


CHECKPOINT = """
checkpoint cp:
    output: "results/cp.txt"
    shell: "echo a > {output}"

rule after_cp:
    input: lambda w: checkpoints.cp.get().output[0]
    output: "results/after.txt"
    shell: "cat {input} > {output}"
"""


def test_checkpoint_outputs_are_claimed(example):
    p = example
    p.append("workflow/rules/count.smk", CHECKPOINT)
    p.sm("new", "base")
    p.commit()
    p.snakemake("base", "results/after.txt")
    (rec,) = p.records("base")
    assert [w["path"] for w in rec["writers"]] == ["results/after.txt", "results/cp.txt"]
    assert "recorded" in p.sm("trace", "results/base/results/cp.txt").stdout


def test_writer_recovered_from_a_killed_run_is_unconfirmed(example):
    # The killed run planned slow.txt, but a later run without hooks wrote it (with top_n 2).
    p = example
    p.append("workflow/rules/count.smk", """
rule slow:
    output: "results/slow.txt"
    params: n=config["stats"]["top_n"]
    shell: "touch ready; if [ {params.n} = 5 ]; then sleep 60; fi; echo {params.n} > {output}"
""")
    p.sm("new", "base")
    p.commit()
    wd = p.root / "results/base"
    driver = subprocess.Popen([sys.executable, "-m", "snakemake", "-c1", "slow"], cwd=wd, env=env(),
                              stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, start_new_session=True)
    try:
        until = time.monotonic() + 30
        while not (wd / "ready").exists() and time.monotonic() < until:
            time.sleep(0.1)
        assert (wd / "ready").exists()
    finally:
        os.killpg(driver.pid, signal.SIGKILL)
        driver.wait(timeout=30)
    p.snakemake("base", "--unlock")
    p.append("config/base.yaml", "stats: {top_n: 2}\n")
    p.commit()
    p.snakemake("base", "--no-hooks", "--rerun-incomplete", "slow")
    assert p.read("results/base/results/slow.txt").strip() == "2"
    p.snakemake("base", "all")
    killed = p.records("base")[0]
    assert killed["outcome"] == "interrupted"
    assert [(w["path"], w["state"]) for w in killed["writers"]] == [("results/slow.txt", "unconfirmed")]
    out = p.sm("trace", "results/base/results/slow.txt").stdout
    assert "writer state: unknown" in out and "the run was killed" in out
    r = p.sm("diff", "results/base/results/slow.txt", f"results/base/{TOP}", check=False)
    assert r.returncode == 2 and "Cannot confirm the producer of results/base/results/slow.txt" in r.stderr


def test_nested_project_ignored_rule_patch_reproduces_output(tmp_path):
    from .conftest import Proj, run

    outer = tmp_path / "outer"
    outer.mkdir()
    subprocess.run(["git", "-C", str(outer), "init", "-q", "-b", "main"], check=True)
    demo = outer / "demo"
    run(["snakemolt", "init", str(demo), "--example"], cwd=outer)
    p = Proj(demo)
    p.sm("new", "base")
    subprocess.run(["git", "-C", str(outer), "add", "-A"], check=True)
    subprocess.run(["git", "-C", str(outer), "-c", "user.name=t", "-c", "user.email=t@t",
                    "commit", "-qm", "init"], check=True)
    (outer / ".git/info/exclude").write_text("demo/workflow/rules/base.smk\n")
    p.write(
        "workflow/rules/base.smk",
        "#: @module: base\n\n#: @summary: top 3\n"
        "use rule stats_top_words as stats_top_words_base with:\n    params:\n        n=3\n",
    )
    p.snakemake("base")
    rec = p.records("base")[0]
    assert rec["git"]["dirty"] is True
    assert rec["git"]["project_prefix"] == "demo"
    assert rec["git"]["ignored_inputs"] == ["workflow/rules/base.smk"]
    patch = p.root / "results/base/.runs" / rec["git"]["patch"]
    clone = tmp_path / "clone"
    subprocess.run(["git", "clone", "-q", str(outer), str(clone)], check=True)
    subprocess.run(["git", "-C", str(clone), "apply", "--binary", str(patch)], check=True)
    assert (clone / "demo/workflow/rules/base.smk").is_file()
    assert not (clone / "workflow/rules/base.smk").exists()
    q = Proj(clone / "demo")
    q.sm("restore", "base")
    q.snakemake("base")
    assert q.read(f"results/base/{TOP}") == p.read(f"results/base/{TOP}")
    assert len(q.read(f"results/base/{TOP}").splitlines()) == 4  # header + 3


@pytest.mark.parametrize("flag", ["--skip-worktree", "--assume-unchanged"])
def test_index_flags_block_lifecycle_and_record_dirty_run(example, tmp_path, flag):
    from .conftest import Proj

    p = example
    p.sm("new", "base")
    p.write(
        "workflow/rules/base.smk",
        "#: @module: base\n\n#: @summary: top 3\n"
        "use rule stats_top_words as stats_top_words_base with:\n    params:\n        n=3\n",
    )
    p.commit()
    p.git("update-index", flag, "workflow/rules/base.smk")
    p.write(
        "workflow/rules/base.smk",
        "#: @module: base\n\n#: @summary: top 2\n"
        "use rule stats_top_words as stats_top_words_base with:\n    params:\n        n=2\n",
    )
    assert p.sm("derive", "base", "kid", check=False).returncode == 2
    assert p.sm("freeze", "base", check=False).returncode == 2
    p.snakemake("base")
    rec = p.records("base")[0]
    assert rec["git"]["dirty"] is True and rec["git"]["patch"]
    assert len(p.read(f"results/base/{TOP}").splitlines()) == 3  # header + 2
    patch = p.root / "results/base/.runs" / rec["git"]["patch"]
    clone = tmp_path / "clone"
    subprocess.run(["git", "clone", "-q", str(p.root), str(clone)], check=True)
    subprocess.run(["git", "-C", str(clone), "apply", "--binary", str(patch)], check=True)
    q = Proj(clone)
    q.sm("restore", "base")
    q.snakemake("base")
    assert q.read(f"results/base/{TOP}") == p.read(f"results/base/{TOP}")


def test_tracked_symlink_target_edit_and_ignored_target_clone(example, tmp_path):
    from .conftest import Proj

    p = example
    p.sm("new", "base")
    p.write(
        "workflow/rules/local.smk",
        "#: @module: local\n\n#: @summary: top 3\n"
        "use rule stats_top_words as stats_top_words_base with:\n    params:\n        n=3\n",
    )
    os.symlink("local.smk", p.root / "workflow/rules/base.smk")
    p.commit()
    # Uncommitted edit behind tracked symlink blocks derive
    p.write(
        "workflow/rules/local.smk",
        "#: @module: local\n\n#: @summary: top 2\n"
        "use rule stats_top_words as stats_top_words_base with:\n    params:\n        n=2\n",
    )
    r = p.sm("derive", "base", "kid", check=False)
    assert r.returncode == 2 and "workflow/rules/local.smk" in r.stderr

    # Ignored symlink target: check and derive fail, run saves patch, clone without patch fails loudly
    p.append(".git/info/exclude", "workflow/rules/local.smk\n")
    p.git("rm", "--cached", "workflow/rules/local.smk")
    p.git("commit", "-qm", "untrack local.smk")
    assert p.sm("check", check=False).returncode == 1
    assert p.sm("derive", "base", "kid", check=False).returncode == 2
    p.snakemake("base")
    rec = p.records("base")[0]
    assert rec["git"]["dirty"] is True and "workflow/rules/local.smk" in rec["git"]["ignored_inputs"]
    patch = p.root / "results/base/.runs" / rec["git"]["patch"]
    clone = tmp_path / "clone"
    subprocess.run(["git", "clone", "-q", str(p.root), str(clone)], check=True)
    q = Proj(clone)
    q.sm("restore", "base")
    # Without applying patch, dangling symlink fails loudly instead of silently producing 5 rows
    r_broken = q.snakemake("base", check=False)
    assert r_broken.returncode != 0 and "broken symlink" in (r_broken.stdout + r_broken.stderr)
    # Applying the saved patch restores local.smk and reproduces the exact output
    subprocess.run(["git", "-C", str(clone), "apply", "--binary", str(patch)], check=True)
    q.snakemake("base")
    assert q.read(f"results/base/{TOP}") == p.read(f"results/base/{TOP}")


def test_run_patch_captures_executed_value_over_staged_assume_unchanged(example, tmp_path):
    from .conftest import Proj

    p = example
    p.sm("new", "base")
    p.commit()
    # Stage top_n=3, mark assume-unchanged, then edit working copy to top_n=2
    p.append("config/base.yaml", "stats: {top_n: 3}\n")
    p.git("add", "config/base.yaml")
    p.git("update-index", "--assume-unchanged", "config/base.yaml")
    p.write("config/base.yaml", "stats: {top_n: 2}\n")
    p.snakemake("base")
    rec = p.records("base")[0]
    assert rec["config"]["stats"]["top_n"] == 2
    assert rec["git"]["dirty"] is True and not rec["git"]["patch_truncated"] and rec["git"]["patch"]
    assert len(p.read(f"results/base/{TOP}").splitlines()) == 3  # header + 2
    patch = p.root / "results/base/.runs" / rec["git"]["patch"]
    clone = tmp_path / "clone"
    subprocess.run(["git", "clone", "-q", str(p.root), str(clone)], check=True)
    subprocess.run(["git", "-C", str(clone), "apply", "--binary", str(patch)], check=True)
    q = Proj(clone)
    q.sm("restore", "base")
    q.snakemake("base")
    assert q.read(f"results/base/{TOP}") == p.read(f"results/base/{TOP}")


def test_ignored_intermediate_symlink_chain_caught_and_replayed(example, tmp_path):
    from .conftest import Proj

    p = example
    p.sm("new", "base")
    p.write(
        "workflow/rules/local.smk",
        "#: @module: local\n\n#: @summary: top 3\n"
        "use rule stats_top_words as stats_top_words_base with:\n    params:\n        n=3\n",
    )
    os.symlink("local.smk", p.root / "workflow/rules/mid.smk")
    os.symlink("mid.smk", p.root / "workflow/rules/base.smk")
    p.append(".git/info/exclude", "workflow/rules/mid.smk\n")
    p.git("add", "config/base.yaml", "workflow/rules/local.smk", "workflow/rules/base.smk")
    p.git("commit", "-qm", "commit link chain without ignored mid")
    assert p.sm("check", check=False).returncode == 1
    assert p.sm("derive", "base", "kid", check=False).returncode == 2
    p.snakemake("base")
    rec = p.records("base")[0]
    assert rec["git"]["dirty"] is True and "workflow/rules/mid.smk" in rec["git"]["ignored_inputs"]
    patch = p.root / "results/base/.runs" / rec["git"]["patch"]
    clone = tmp_path / "clone"
    subprocess.run(["git", "clone", "-q", str(p.root), str(clone)], check=True)
    subprocess.run(["git", "-C", str(clone), "apply", "--binary", str(patch)], check=True)
    assert (clone / "workflow/rules/mid.smk").is_symlink()
    q = Proj(clone)
    q.sm("restore", "base")
    q.snakemake("base")
    assert q.read(f"results/base/{TOP}") == p.read(f"results/base/{TOP}")
    assert len(q.read(f"results/base/{TOP}").splitlines()) == 4  # header + 3


def test_nested_project_ignores_large_sibling_untracked_file(tmp_path):
    from .conftest import Proj, run

    outer = tmp_path / "outer"
    outer.mkdir()
    subprocess.run(["git", "-C", str(outer), "init", "-q", "-b", "main"], check=True)
    demo = outer / "demo"
    run(["snakemolt", "init", str(demo), "--example"], cwd=outer)
    p = Proj(demo)
    p.sm("new", "base")
    subprocess.run(["git", "-C", str(outer), "add", "-A"], check=True)
    subprocess.run(["git", "-C", str(outer), "-c", "user.name=t", "-c", "user.email=t@t",
                    "commit", "-qm", "init"], check=True)
    (outer / "other").mkdir()
    (outer / "other/notes.txt").write_text("unrelated\n")
    (outer / "other/big.bin").write_bytes(b"\0" * (6 * 1024 * 1024))
    (outer / ".git/info/exclude").write_text("demo/workflow/rules/base.smk\n")
    p.write(
        "workflow/rules/base.smk",
        "#: @module: base\n\n#: @summary: top 3\n"
        "use rule stats_top_words as stats_top_words_base with:\n    params:\n        n=3\n",
    )
    p.snakemake("base")
    rec = p.records("base")[0]
    assert not rec["git"]["patch_truncated"] and rec["git"]["patch"]
    patch_bytes = (p.root / "results/base/.runs" / rec["git"]["patch"]).read_bytes()
    assert b"other/notes.txt" not in patch_bytes and b"other/big.bin" not in patch_bytes
    assert b"demo/workflow/rules/base.smk" in patch_bytes


def test_directory_symlink_dotdot_and_ignored_dir_symlink(example, tmp_path):
    from snakemolt import yamlio

    from .conftest import Proj

    p = example
    p.sm("new", "base")
    # Layout 1: base.smk -> live/../local.smk, live -> defs/current
    p.write("workflow/rules/defs/current/.gitkeep", "")
    p.write(
        "workflow/rules/defs/local.smk",
        "#: @module: defs_local\n\n#: @summary: top 3\n"
        "use rule stats_top_words as stats_top_words_base with:\n    params:\n        n=3\n",
    )
    p.write(
        "workflow/rules/local.smk",
        "#: @module: wrong_local\n\n#: @summary: top 7\n"
        "use rule stats_top_words as stats_top_words_base with:\n    params:\n        n=7\n",
    )
    os.symlink("defs/current", p.root / "workflow/rules/live")
    os.symlink("live/../local.smk", p.root / "workflow/rules/base.smk")
    p.commit()
    p.sm("derive", "base", "kid")
    lin = yamlio.load(p.root / "config/lineage/kid.yaml")
    real_blob = p.git("rev-parse", "HEAD:workflow/rules/defs/local.smk").strip()
    wrong_blob = p.git("rev-parse", "HEAD:workflow/rules/local.smk").strip()
    assert lin["derived"]["baseline"]["overrides"]["workflow/rules/base.smk"] == real_blob
    assert real_blob != wrong_blob
    p.commit()
    # Uncommitted edit to defs/local.smk must block derive
    p.write(
        "workflow/rules/defs/local.smk",
        "#: @module: defs_local\n\n#: @summary: top 2\n"
        "use rule stats_top_words as stats_top_words_base with:\n    params:\n        n=2\n",
    )
    r = p.sm("derive", "base", "kid2", check=False)
    assert r.returncode == 2 and "defs/local.smk" in r.stderr

    # Layout 2: ignored directory symlink live -> defs
    p.git("checkout", "--", "workflow/rules/defs/local.smk")
    (p.root / "workflow/rules/base.smk").unlink()
    (p.root / "workflow/rules/live").unlink()
    os.symlink("defs", p.root / "workflow/rules/live")
    os.symlink("live/local.smk", p.root / "workflow/rules/base.smk")
    p.append(".git/info/exclude", "workflow/rules/live\n")
    p.git("rm", "--cached", "workflow/rules/live")
    p.git("add", "workflow/rules/base.smk")
    p.git("commit", "-qm", "ignored dir symlink")
    assert p.sm("check", check=False).returncode == 1
    assert p.sm("derive", "base", "kid3", check=False).returncode == 2
    p.snakemake("base")
    rec = p.records("base")[-1]
    assert rec["git"]["dirty"] is True and "workflow/rules/live" in rec["git"]["ignored_inputs"]
    patch = p.root / "results/base/.runs" / rec["git"]["patch"]
    clone = tmp_path / "clone"
    subprocess.run(["git", "clone", "-q", str(p.root), str(clone)], check=True)
    subprocess.run(["git", "-C", str(clone), "apply", "--binary", str(patch)], check=True)
    assert (clone / "workflow/rules/live").is_symlink()
    q = Proj(clone)
    q.sm("restore", "base")
    q.snakemake("base")
    assert q.read(f"results/base/{TOP}") == p.read(f"results/base/{TOP}")
    assert len(q.read(f"results/base/{TOP}").splitlines()) == 4


def test_nested_project_external_symlink_same_relative_name_collision(tmp_path):
    from .conftest import Proj, run

    outer = tmp_path / "outer"
    outer.mkdir()
    subprocess.run(["git", "-C", str(outer), "init", "-q", "-b", "main"], check=True)
    demo = outer / "demo"
    run(["snakemolt", "init", str(demo), "--example"], cwd=outer)
    p = Proj(demo)
    p.sm("new", "base")
    p.write("shared/v.smk", "# unrelated tracked file inside demo\n")
    (outer / "shared").mkdir()
    (outer / "shared/v.smk").write_text(
        "#: @module: ext\n\n#: @summary: top 3\n"
        "use rule stats_top_words as stats_top_words_base with:\n    params:\n        n=3\n"
    )
    os.symlink("../../../shared/v.smk", demo / "workflow/rules/base.smk")
    # Commit demo (including demo/shared/v.smk and base.smk), leave outer/shared/v.smk untracked
    subprocess.run(["git", "-C", str(outer), "add", "demo"], check=True)
    subprocess.run(["git", "-C", str(outer), "-c", "user.name=t", "-c", "user.email=t@t",
                    "commit", "-qm", "init"], check=True)
    p.snakemake("base")
    rec = p.records("base")[0]
    assert rec["git"]["dirty"] is True and rec["git"]["patch"]
    patch = demo / "results/base/.runs" / rec["git"]["patch"]
    clone = tmp_path / "clone"
    subprocess.run(["git", "clone", "-q", str(outer), str(clone)], check=True)
    subprocess.run(["git", "-C", str(clone), "apply", "--binary", str(patch)], check=True)
    assert (clone / "shared/v.smk").is_file()
    q = Proj(clone / "demo")
    q.sm("restore", "base")
    q.snakemake("base")
    assert q.read(f"results/base/{TOP}") == p.read(f"results/base/{TOP}")
    assert len(q.read(f"results/base/{TOP}").splitlines()) == 4


def test_accented_ignored_and_external_filenames_in_run_records(example, tmp_path):
    from .conftest import Proj, run

    # 1) Ignored accented symlink target under default core.quotePath=true
    p = example
    p.sm("new", "base")
    p.write(
        "workflow/rules/città.smk",
        "#: @module: citta\n\n#: @summary: top 3\n"
        "use rule stats_top_words as stats_top_words_base with:\n    params:\n        n=3\n",
    )
    os.symlink("città.smk", p.root / "workflow/rules/base.smk")
    p.append(".git/info/exclude", "workflow/rules/citt*.smk\n")
    p.git("add", "config/base.yaml", "workflow/rules/base.smk")
    p.git("commit", "-qm", "accented link")
    assert p.sm("check", check=False).returncode == 1
    assert p.sm("derive", "base", "kid", check=False).returncode == 2
    p.snakemake("base")
    rec = p.records("base")[0]
    assert rec["git"]["dirty"] is True and "workflow/rules/città.smk" in rec["git"]["ignored_inputs"]
    patch = p.root / "results/base/.runs" / rec["git"]["patch"]
    clone = tmp_path / "clone1"
    subprocess.run(["git", "clone", "-q", str(p.root), str(clone)], check=True)
    subprocess.run(["git", "-C", str(clone), "apply", "--binary", str(patch)], check=True)
    q = Proj(clone)
    q.sm("restore", "base")
    q.snakemake("base")
    assert q.read(f"results/base/{TOP}") == p.read(f"results/base/{TOP}")

    # 2) Nested project with untracked external accented target
    outer = tmp_path / "outer"
    outer.mkdir()
    subprocess.run(["git", "-C", str(outer), "init", "-q", "-b", "main"], check=True)
    demo = outer / "demo"
    run(["snakemolt", "init", str(demo), "--example"], cwd=outer)
    pn = Proj(demo)
    pn.sm("new", "base")
    (outer / "shared").mkdir()
    (outer / "shared/città.smk").write_text(
        "#: @module: ext\n\n#: @summary: top 3\n"
        "use rule stats_top_words as stats_top_words_base with:\n    params:\n        n=3\n"
    )
    os.symlink("../../../shared/città.smk", demo / "workflow/rules/base.smk")
    subprocess.run(["git", "-C", str(outer), "add", "demo"], check=True)
    subprocess.run(["git", "-C", str(outer), "-c", "user.name=t", "-c", "user.email=t@t",
                    "commit", "-qm", "init"], check=True)
    pn.snakemake("base")
    rec2 = pn.records("base")[0]
    assert rec2["git"]["dirty"] is True and rec2["git"]["patch"]
    patch2 = demo / "results/base/.runs" / rec2["git"]["patch"]
    clone2 = tmp_path / "clone2"
    subprocess.run(["git", "clone", "-q", str(outer), str(clone2)], check=True)
    subprocess.run(["git", "-C", str(clone2), "apply", "--binary", str(patch2)], check=True)
    q2 = Proj(clone2 / "demo")
    q2.sm("restore", "base")
    q2.snakemake("base")
    assert q2.read(f"results/base/{TOP}") == pn.read(f"results/base/{TOP}")


def test_multi_checkpoint_records_writers_finished_between_checkpoints(example):
    p = example
    p.append("workflow/rules/count.smk", """
checkpoint cp1:
    output: "results/cp1.txt"
    shell: "echo mid > {output}"

rule mid:
    output: "results/mid.txt"
    shell: "echo middle > {output}"

def _after_cp1(wc):
    with checkpoints.cp1.get().output[0].open() as f:
        name = f.read().strip()
    return f"results/{name}.txt"

checkpoint cp2:
    input: _after_cp1
    output: "results/cp2.txt"
    shell: "echo fin > {output}"

def _after_cp2(wc):
    with checkpoints.cp2.get().output[0].open() as f:
        name = f.read().strip()
    return f"results/{name}.txt"

rule fin:
    input: "results/cp2.txt"
    output: "results/fin.txt"
    shell: "cat {input} > {output}"

rule done_two_cp:
    input: _after_cp2
    output: "results/done_two_cp.txt"
    shell: "cat {input} > {output}"
""")
    p.sm("new", "base")
    p.commit()
    p.snakemake("base", "results/done_two_cp.txt")
    rec = p.records("base")[-1]
    written = {w["path"] for w in rec["writers"]}
    assert "results/mid.txt" in written
    assert "writer state: recorded" in p.sm("trace", "results/base/results/mid.txt").stdout
