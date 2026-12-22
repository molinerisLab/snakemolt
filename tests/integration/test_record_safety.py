import os
import signal
import subprocess
import sys
import time

import pytest

from .conftest import command_environment

pytestmark = pytest.mark.integration

TOP_WORDS_OUTPUT = "results/stats/top_words.tsv"


def test_dirty_submodule_patch_roundtrip_and_inheritance(example, tmp_path):
    project = example
    module_source = tmp_path / "module"
    module_source.mkdir()
    project.git("-C", str(module_source), "init", "-q")
    (module_source / "script.py").write_text("print('original')\n")
    project.git("-C", str(module_source), "add", ".")
    project.git("-C", str(module_source), "commit", "-qm", "module")
    module_relative_path = "workflow/modules/extra module"
    project.git(
        "-c", "protocol.file.allow=always", "submodule", "add", "-q", str(module_source), module_relative_path
    )
    project.snakemolt("new", "base")
    project.commit()
    module = project.root / module_relative_path
    script = module / "script.py"
    script.write_bytes(b"print('staged')\r\n")
    project.git("-C", module_relative_path, "add", "script.py")
    script.write_bytes(b"print('final')\r\n")
    binary = module / "new file.bin"
    binary.write_bytes(b"\x00\x01\xff\xfe")
    project.snakemake("base")
    record = project.run_records("base")[0]["git"]["modules"][0]
    assert not project.run_records("base")[0]["git"]["dirty"]
    assert record["dirty"] and record["path"] == module_relative_path
    assert record["untracked"][0]["path"] == "new file.bin"
    assert not record["patch_truncated"]
    trace_output = project.snakemolt("trace", "results/base/results/stats/top_words.tsv").stdout
    assert (
        "+ uncommitted changes" in trace_output
        and f"uncommitted changes in {module_relative_path}:" in trace_output
    )
    project.snakemolt("derive", "base", "kid", "--copy")
    patch = project.root / "results/kid/.runs/inherited" / record["patch"]
    restored = tmp_path / "restored"
    project.git("clone", "-q", str(module_source), str(restored))
    project.git("-C", str(restored), "checkout", "-q", record["commit"])
    project.git("-C", str(restored), "apply", "--binary", str(patch))
    assert (restored / "script.py").read_bytes() == script.read_bytes()
    assert (restored / binary.name).read_bytes() == binary.read_bytes()


def test_concurrent_runs_claim_only_their_own_jobs(example):
    # Snakemake lets runs with disjoint outputs share a working directory; each run's record
    # claims only outputs of its own jobs, even when another run (with or without hooks)
    # writes during its time window. Inspecting the analysis keeps working meanwhile.
    project = example
    project.append(
        "workflow/rules/count.smk",
        """
rule slow:
    output: "results/slow.txt"
    shell: "touch ready && while [ ! -f release ]; do sleep 0.1; done && echo slow > {output}"

rule fast:
    output: "results/fast.txt"
    shell: "echo fast > {output}"

rule quiet:
    output: "results/quiet.txt"
    shell: "echo quiet > {output}"
""",
    )
    project.snakemolt("new", "base")
    project.commit()
    workdir = project.root / "results/base"
    with (workdir / "driver.log").open("w") as log:
        driver = subprocess.Popen([sys.executable, "-m", "snakemake", "-c1", "slow"],
                                  cwd=workdir, env=command_environment(), stdout=log, stderr=subprocess.STDOUT)
        try:
            deadline = time.monotonic() + 30
            while not (workdir / "ready").exists() and driver.poll() is None and time.monotonic() < deadline:
                time.sleep(0.1)
            assert (workdir / "ready").exists(), (workdir / "driver.log").read_text()
            assert "fast" in project.snakemake("base", "-n", "fast").stdout
            project.snakemolt("run", "base", "-c1", "fast")
            # the slow run is alive: the fast run must not close its record as interrupted
            assert [run_record["outcome"] for run_record in project.run_records("base")] == ["running", "succeeded"]
            project.snakemake("base", "--no-hooks", "quiet")
            assert project.snakemolt("derive", "base", "kid", "--copy", check=False).returncode == 2
        finally:
            (workdir / "release").touch()
            driver.wait(timeout=30)
    assert driver.returncode == 0, (workdir / "driver.log").read_text()
    assert [
        [writer["path"] for writer in run_record["writers"]] for run_record in project.run_records("base")
    ] == [["results/slow.txt"], ["results/fast.txt"]]
    assert all(
        "closed_by" not in run_record and "planned_outputs" not in run_record
        for run_record in project.run_records("base")
    )


def test_killed_run_is_closed_with_its_own_outputs_only(example):
    project = example
    project.append(
        "workflow/rules/count.smk",
        """
rule slow:
    output: "results/slow.txt"
    shell: "touch ready && while [ ! -f release ]; do sleep 0.1; done && echo slow > {output}"

rule quiet:
    output: "results/quiet.txt"
    shell: "echo quiet > {output}"
""",
    )
    project.snakemolt("new", "base")
    project.commit()
    workdir = project.root / "results/base"
    driver = subprocess.Popen(
        [sys.executable, "-m", "snakemake", "-c1", "slow"],
        cwd=workdir,
        env=command_environment(),
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
    )
    try:
        deadline = time.monotonic() + 30
        while not (workdir / "ready").exists() and time.monotonic() < deadline:
            time.sleep(0.1)
        assert (workdir / "ready").exists()
        project.snakemake("base", "--no-hooks", "quiet")  # written in the killed run's window
        driver.kill()
        driver.wait(timeout=30)
        project.snakemake("base", "all")
    finally:
        (workdir / "release").touch()
    killed, last = project.run_records("base")
    assert killed["outcome"] == "interrupted" and killed["closed_by"] == last["id"]
    assert killed["writers"] == [] and "planned_outputs" not in killed


CHECKPOINT_RULES = """
checkpoint cp:
    output: "results/cp.txt"
    shell: "echo a > {output}"

rule after_cp:
    input: lambda w: checkpoints.cp.get().output[0]
    output: "results/after.txt"
    shell: "cat {input} > {output}"
"""


def test_checkpoint_outputs_are_claimed(example):
    project = example
    project.append("workflow/rules/count.smk", CHECKPOINT_RULES)
    project.snakemolt("new", "base")
    project.commit()
    project.snakemake("base", "results/after.txt")
    (run_record,) = project.run_records("base")
    assert [writer["path"] for writer in run_record["writers"]] == ["results/after.txt", "results/cp.txt"]
    assert "recorded" in project.snakemolt("trace", "results/base/results/cp.txt").stdout


def test_writer_recovered_from_a_killed_run_is_unconfirmed(example):
    # The killed run planned slow.txt, but a later run without hooks wrote it (with top_n 2).
    project = example
    project.append(
        "workflow/rules/count.smk",
        """
rule slow:
    output: "results/slow.txt"
    params: n=config["stats"]["top_n"]
    shell: "touch ready; if [ {params.n} = 5 ]; then sleep 60; fi; echo {params.n} > {output}"
""",
    )
    project.snakemolt("new", "base")
    project.commit()
    workdir = project.root / "results/base"
    driver = subprocess.Popen(
        [sys.executable, "-m", "snakemake", "-c1", "slow"],
        cwd=workdir,
        env=command_environment(),
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
        start_new_session=True,
    )
    try:
        deadline = time.monotonic() + 30
        while not (workdir / "ready").exists() and time.monotonic() < deadline:
            time.sleep(0.1)
        assert (workdir / "ready").exists()
    finally:
        os.killpg(driver.pid, signal.SIGKILL)
        driver.wait(timeout=30)
    project.snakemake("base", "--unlock")
    project.append("config/base.yaml", "stats: {top_n: 2}\n")
    project.commit()
    project.snakemake("base", "--no-hooks", "--rerun-incomplete", "slow")
    assert project.read("results/base/results/slow.txt").strip() == "2"
    project.snakemake("base", "all")
    killed = project.run_records("base")[0]
    assert killed["outcome"] == "interrupted"
    assert [(writer["path"], writer["state"]) for writer in killed["writers"]] == [
        ("results/slow.txt", "unconfirmed")
    ]
    command_output = project.snakemolt("trace", "results/base/results/slow.txt").stdout
    assert "writer state: unknown" in command_output and "the run was killed" in command_output
    command_result = project.snakemolt(
        "diff", "results/base/results/slow.txt", f"results/base/{TOP_WORDS_OUTPUT}", check=False
    )
    assert (
        command_result.returncode == 2
        and "Cannot confirm the producer of results/base/results/slow.txt" in command_result.stderr
    )


def test_nested_project_ignored_rule_patch_reproduces_output(tmp_path):
    from .conftest import WorkflowProject, run_command

    outer = tmp_path / "outer"
    outer.mkdir()
    subprocess.run(["git", "-C", str(outer), "init", "-q", "-b", "main"], check=True)
    demo = outer / "demo"
    run_command(["snakemolt", "init", str(demo), "--example"], cwd=outer)
    project = WorkflowProject(demo)
    project.snakemolt("new", "base")
    subprocess.run(["git", "-C", str(outer), "add", "-A"], check=True)
    subprocess.run(["git", "-C", str(outer), "-c", "user.name=t", "-c", "user.email=t@t",
                    "commit", "-qm", "init"], check=True)
    (outer / ".git/info/exclude").write_text("demo/workflow/rules/base.smk\n")
    project.write(
        "workflow/rules/base.smk",
        "#: @module: base\n\n#: @summary: top 3\n"
        "use rule stats_top_words as stats_top_words_base with:\n    params:\n        n=3\n",
    )
    project.snakemake("base")
    run_record = project.run_records("base")[0]
    assert run_record["git"]["dirty"] is True
    assert run_record["git"]["project_prefix"] == "demo"
    assert run_record["git"]["ignored_inputs"] == ["workflow/rules/base.smk"]
    patch = project.root / "results/base/.runs" / run_record["git"]["patch"]
    clone = tmp_path / "clone"
    subprocess.run(["git", "clone", "-q", str(outer), str(clone)], check=True)
    subprocess.run(["git", "-C", str(clone), "apply", "--binary", str(patch)], check=True)
    assert (clone / "demo/workflow/rules/base.smk").is_file()
    assert not (clone / "workflow/rules/base.smk").exists()
    cloned_project = WorkflowProject(clone / "demo")
    cloned_project.snakemolt("restore", "base")
    cloned_project.snakemake("base")
    assert cloned_project.read(f"results/base/{TOP_WORDS_OUTPUT}") == project.read(
        f"results/base/{TOP_WORDS_OUTPUT}"
    )
    assert len(cloned_project.read(f"results/base/{TOP_WORDS_OUTPUT}").splitlines()) == 4  # header + 3


@pytest.mark.parametrize("flag", ["--skip-worktree", "--assume-unchanged"])
def test_index_flags_block_lifecycle_and_record_dirty_run(example, tmp_path, flag):
    from .conftest import WorkflowProject

    project = example
    project.snakemolt("new", "base")
    project.write(
        "workflow/rules/base.smk",
        "#: @module: base\n\n#: @summary: top 3\n"
        "use rule stats_top_words as stats_top_words_base with:\n    params:\n        n=3\n",
    )
    project.commit()
    project.git("update-index", flag, "workflow/rules/base.smk")
    project.write(
        "workflow/rules/base.smk",
        "#: @module: base\n\n#: @summary: top 2\n"
        "use rule stats_top_words as stats_top_words_base with:\n    params:\n        n=2\n",
    )
    assert project.snakemolt("derive", "base", "kid", check=False).returncode == 2
    assert project.snakemolt("freeze", "base", check=False).returncode == 2
    project.snakemake("base")
    run_record = project.run_records("base")[0]
    assert run_record["git"]["dirty"] is True and run_record["git"]["patch"]
    assert len(project.read(f"results/base/{TOP_WORDS_OUTPUT}").splitlines()) == 3  # header + 2
    patch = project.root / "results/base/.runs" / run_record["git"]["patch"]
    clone = tmp_path / "clone"
    subprocess.run(["git", "clone", "-q", str(project.root), str(clone)], check=True)
    subprocess.run(["git", "-C", str(clone), "apply", "--binary", str(patch)], check=True)
    cloned_project = WorkflowProject(clone)
    cloned_project.snakemolt("restore", "base")
    cloned_project.snakemake("base")
    assert cloned_project.read(f"results/base/{TOP_WORDS_OUTPUT}") == project.read(
        f"results/base/{TOP_WORDS_OUTPUT}"
    )


def test_tracked_symlink_target_edit_and_ignored_target_clone(example, tmp_path):
    from .conftest import WorkflowProject

    project = example
    project.snakemolt("new", "base")
    project.write(
        "workflow/rules/local.smk",
        "#: @module: local\n\n#: @summary: top 3\n"
        "use rule stats_top_words as stats_top_words_base with:\n    params:\n        n=3\n",
    )
    os.symlink("local.smk", project.root / "workflow/rules/base.smk")
    project.commit()
    # Uncommitted edit behind tracked symlink blocks derive
    project.write(
        "workflow/rules/local.smk",
        "#: @module: local\n\n#: @summary: top 2\n"
        "use rule stats_top_words as stats_top_words_base with:\n    params:\n        n=2\n",
    )
    command_result = project.snakemolt("derive", "base", "kid", check=False)
    assert command_result.returncode == 2 and "workflow/rules/local.smk" in command_result.stderr

    # Ignored symlink target: check and derive fail, run saves patch, clone without patch fails loudly
    project.append(".git/info/exclude", "workflow/rules/local.smk\n")
    project.git("rm", "--cached", "workflow/rules/local.smk")
    project.git("commit", "-qm", "untrack local.smk")
    assert project.snakemolt("check", check=False).returncode == 1
    assert project.snakemolt("derive", "base", "kid", check=False).returncode == 2
    project.snakemake("base")
    run_record = project.run_records("base")[0]
    assert run_record["git"]["dirty"] is True and "workflow/rules/local.smk" in run_record["git"]["ignored_inputs"]
    patch = project.root / "results/base/.runs" / run_record["git"]["patch"]
    clone = tmp_path / "clone"
    subprocess.run(["git", "clone", "-q", str(project.root), str(clone)], check=True)
    cloned_project = WorkflowProject(clone)
    cloned_project.snakemolt("restore", "base")
    # Without applying patch, dangling symlink fails loudly instead of silently producing 5 rows
    broken_run_result = cloned_project.snakemake("base", check=False)
    assert broken_run_result.returncode != 0 and "broken symlink" in (
        broken_run_result.stdout + broken_run_result.stderr
    )
    # Applying the saved patch restores local.smk and reproduces the exact output
    subprocess.run(["git", "-C", str(clone), "apply", "--binary", str(patch)], check=True)
    cloned_project.snakemake("base")
    assert cloned_project.read(f"results/base/{TOP_WORDS_OUTPUT}") == project.read(
        f"results/base/{TOP_WORDS_OUTPUT}"
    )


def test_run_patch_captures_executed_value_over_staged_assume_unchanged(example, tmp_path):
    from .conftest import WorkflowProject

    project = example
    project.snakemolt("new", "base")
    project.commit()
    # Stage top_n=3, mark assume-unchanged, then edit working copy to top_n=2
    project.append("config/base.yaml", "stats: {top_n: 3}\n")
    project.git("add", "config/base.yaml")
    project.git("update-index", "--assume-unchanged", "config/base.yaml")
    project.write("config/base.yaml", "stats: {top_n: 2}\n")
    project.snakemake("base")
    run_record = project.run_records("base")[0]
    assert run_record["config"]["stats"]["top_n"] == 2
    assert (
        run_record["git"]["dirty"] is True
        and not run_record["git"]["patch_truncated"]
        and run_record["git"]["patch"]
    )
    assert len(project.read(f"results/base/{TOP_WORDS_OUTPUT}").splitlines()) == 3  # header + 2
    patch = project.root / "results/base/.runs" / run_record["git"]["patch"]
    clone = tmp_path / "clone"
    subprocess.run(["git", "clone", "-q", str(project.root), str(clone)], check=True)
    subprocess.run(["git", "-C", str(clone), "apply", "--binary", str(patch)], check=True)
    cloned_project = WorkflowProject(clone)
    cloned_project.snakemolt("restore", "base")
    cloned_project.snakemake("base")
    assert cloned_project.read(f"results/base/{TOP_WORDS_OUTPUT}") == project.read(
        f"results/base/{TOP_WORDS_OUTPUT}"
    )


def test_ignored_intermediate_symlink_chain_caught_and_replayed(example, tmp_path):
    from .conftest import WorkflowProject

    project = example
    project.snakemolt("new", "base")
    project.write(
        "workflow/rules/local.smk",
        "#: @module: local\n\n#: @summary: top 3\n"
        "use rule stats_top_words as stats_top_words_base with:\n    params:\n        n=3\n",
    )
    os.symlink("local.smk", project.root / "workflow/rules/mid.smk")
    os.symlink("mid.smk", project.root / "workflow/rules/base.smk")
    project.append(".git/info/exclude", "workflow/rules/mid.smk\n")
    project.git("add", "config/base.yaml", "workflow/rules/local.smk", "workflow/rules/base.smk")
    project.git("commit", "-qm", "commit link chain without ignored mid")
    assert project.snakemolt("check", check=False).returncode == 1
    assert project.snakemolt("derive", "base", "kid", check=False).returncode == 2
    project.snakemake("base")
    run_record = project.run_records("base")[0]
    assert run_record["git"]["dirty"] is True and "workflow/rules/mid.smk" in run_record["git"]["ignored_inputs"]
    patch = project.root / "results/base/.runs" / run_record["git"]["patch"]
    clone = tmp_path / "clone"
    subprocess.run(["git", "clone", "-q", str(project.root), str(clone)], check=True)
    subprocess.run(["git", "-C", str(clone), "apply", "--binary", str(patch)], check=True)
    assert (clone / "workflow/rules/mid.smk").is_symlink()
    cloned_project = WorkflowProject(clone)
    cloned_project.snakemolt("restore", "base")
    cloned_project.snakemake("base")
    assert cloned_project.read(f"results/base/{TOP_WORDS_OUTPUT}") == project.read(
        f"results/base/{TOP_WORDS_OUTPUT}"
    )
    assert len(cloned_project.read(f"results/base/{TOP_WORDS_OUTPUT}").splitlines()) == 4  # header + 3


def test_nested_project_ignores_large_sibling_untracked_file(tmp_path):
    from .conftest import WorkflowProject, run_command

    outer = tmp_path / "outer"
    outer.mkdir()
    subprocess.run(["git", "-C", str(outer), "init", "-q", "-b", "main"], check=True)
    demo = outer / "demo"
    run_command(["snakemolt", "init", str(demo), "--example"], cwd=outer)
    project = WorkflowProject(demo)
    project.snakemolt("new", "base")
    subprocess.run(["git", "-C", str(outer), "add", "-A"], check=True)
    subprocess.run(["git", "-C", str(outer), "-c", "user.name=t", "-c", "user.email=t@t",
                    "commit", "-qm", "init"], check=True)
    (outer / "other").mkdir()
    (outer / "other/notes.txt").write_text("unrelated\n")
    (outer / "other/big.bin").write_bytes(b"\0" * (6 * 1024 * 1024))
    (outer / ".git/info/exclude").write_text("demo/workflow/rules/base.smk\n")
    project.write(
        "workflow/rules/base.smk",
        "#: @module: base\n\n#: @summary: top 3\n"
        "use rule stats_top_words as stats_top_words_base with:\n    params:\n        n=3\n",
    )
    project.snakemake("base")
    run_record = project.run_records("base")[0]
    assert not run_record["git"]["patch_truncated"] and run_record["git"]["patch"]
    patch_bytes = (project.root / "results/base/.runs" / run_record["git"]["patch"]).read_bytes()
    assert b"other/notes.txt" not in patch_bytes and b"other/big.bin" not in patch_bytes
    assert b"demo/workflow/rules/base.smk" in patch_bytes


def test_directory_symlink_dotdot_and_ignored_dir_symlink(example, tmp_path):
    from snakemolt import yamlio

    from .conftest import WorkflowProject

    project = example
    project.snakemolt("new", "base")
    # Layout 1: base.smk -> live/../local.smk, live -> defs/current
    project.write("workflow/rules/defs/current/.gitkeep", "")
    project.write(
        "workflow/rules/defs/local.smk",
        "#: @module: defs_local\n\n#: @summary: top 3\n"
        "use rule stats_top_words as stats_top_words_base with:\n    params:\n        n=3\n",
    )
    project.write(
        "workflow/rules/local.smk",
        "#: @module: wrong_local\n\n#: @summary: top 7\n"
        "use rule stats_top_words as stats_top_words_base with:\n    params:\n        n=7\n",
    )
    os.symlink("defs/current", project.root / "workflow/rules/live")
    os.symlink("live/../local.smk", project.root / "workflow/rules/base.smk")
    project.commit()
    project.snakemolt("derive", "base", "kid")
    lineage_data = yamlio.load(project.root / "config/lineage/kid.yaml")
    real_blob = project.git("rev-parse", "HEAD:workflow/rules/defs/local.smk").strip()
    wrong_blob = project.git("rev-parse", "HEAD:workflow/rules/local.smk").strip()
    assert lineage_data["derived"]["baseline"]["overrides"]["workflow/rules/base.smk"] == real_blob
    assert real_blob != wrong_blob
    project.commit()
    # Uncommitted edit to defs/local.smk must block derive
    project.write(
        "workflow/rules/defs/local.smk",
        "#: @module: defs_local\n\n#: @summary: top 2\n"
        "use rule stats_top_words as stats_top_words_base with:\n    params:\n        n=2\n",
    )
    command_result = project.snakemolt("derive", "base", "kid2", check=False)
    assert command_result.returncode == 2 and "defs/local.smk" in command_result.stderr

    # Layout 2: ignored directory symlink live -> defs
    project.git("checkout", "--", "workflow/rules/defs/local.smk")
    (project.root / "workflow/rules/base.smk").unlink()
    (project.root / "workflow/rules/live").unlink()
    os.symlink("defs", project.root / "workflow/rules/live")
    os.symlink("live/local.smk", project.root / "workflow/rules/base.smk")
    project.append(".git/info/exclude", "workflow/rules/live\n")
    project.git("rm", "--cached", "workflow/rules/live")
    project.git("add", "workflow/rules/base.smk")
    project.git("commit", "-qm", "ignored dir symlink")
    assert project.snakemolt("check", check=False).returncode == 1
    assert project.snakemolt("derive", "base", "kid3", check=False).returncode == 2
    project.snakemake("base")
    run_record = project.run_records("base")[-1]
    assert run_record["git"]["dirty"] is True and "workflow/rules/live" in run_record["git"]["ignored_inputs"]
    patch = project.root / "results/base/.runs" / run_record["git"]["patch"]
    clone = tmp_path / "clone"
    subprocess.run(["git", "clone", "-q", str(project.root), str(clone)], check=True)
    subprocess.run(["git", "-C", str(clone), "apply", "--binary", str(patch)], check=True)
    assert (clone / "workflow/rules/live").is_symlink()
    cloned_project = WorkflowProject(clone)
    cloned_project.snakemolt("restore", "base")
    cloned_project.snakemake("base")
    assert cloned_project.read(f"results/base/{TOP_WORDS_OUTPUT}") == project.read(
        f"results/base/{TOP_WORDS_OUTPUT}"
    )
    assert len(cloned_project.read(f"results/base/{TOP_WORDS_OUTPUT}").splitlines()) == 4


def test_nested_project_external_symlink_same_relative_name_collision(tmp_path):
    from .conftest import WorkflowProject, run_command

    outer = tmp_path / "outer"
    outer.mkdir()
    subprocess.run(["git", "-C", str(outer), "init", "-q", "-b", "main"], check=True)
    demo = outer / "demo"
    run_command(["snakemolt", "init", str(demo), "--example"], cwd=outer)
    project = WorkflowProject(demo)
    project.snakemolt("new", "base")
    project.write("shared/v.smk", "# unrelated tracked file inside demo\n")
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
    project.snakemake("base")
    run_record = project.run_records("base")[0]
    assert run_record["git"]["dirty"] is True and run_record["git"]["patch"]
    patch = demo / "results/base/.runs" / run_record["git"]["patch"]
    clone = tmp_path / "clone"
    subprocess.run(["git", "clone", "-q", str(outer), str(clone)], check=True)
    subprocess.run(["git", "-C", str(clone), "apply", "--binary", str(patch)], check=True)
    assert (clone / "shared/v.smk").is_file()
    cloned_project = WorkflowProject(clone / "demo")
    cloned_project.snakemolt("restore", "base")
    cloned_project.snakemake("base")
    assert cloned_project.read(f"results/base/{TOP_WORDS_OUTPUT}") == project.read(
        f"results/base/{TOP_WORDS_OUTPUT}"
    )
    assert len(cloned_project.read(f"results/base/{TOP_WORDS_OUTPUT}").splitlines()) == 4


def test_accented_ignored_and_external_filenames_in_run_records(example, tmp_path):
    from .conftest import WorkflowProject, run_command

    # 1) Ignored accented symlink target under default core.quotePath=true
    project = example
    project.snakemolt("new", "base")
    project.write(
        "workflow/rules/città.smk",
        "#: @module: citta\n\n#: @summary: top 3\n"
        "use rule stats_top_words as stats_top_words_base with:\n    params:\n        n=3\n",
    )
    os.symlink("città.smk", project.root / "workflow/rules/base.smk")
    project.append(".git/info/exclude", "workflow/rules/citt*.smk\n")
    project.git("add", "config/base.yaml", "workflow/rules/base.smk")
    project.git("commit", "-qm", "accented link")
    assert project.snakemolt("check", check=False).returncode == 1
    assert project.snakemolt("derive", "base", "kid", check=False).returncode == 2
    project.snakemake("base")
    run_record = project.run_records("base")[0]
    assert run_record["git"]["dirty"] is True and "workflow/rules/città.smk" in run_record["git"]["ignored_inputs"]
    patch = project.root / "results/base/.runs" / run_record["git"]["patch"]
    clone = tmp_path / "clone1"
    subprocess.run(["git", "clone", "-q", str(project.root), str(clone)], check=True)
    subprocess.run(["git", "-C", str(clone), "apply", "--binary", str(patch)], check=True)
    cloned_project = WorkflowProject(clone)
    cloned_project.snakemolt("restore", "base")
    cloned_project.snakemake("base")
    assert cloned_project.read(f"results/base/{TOP_WORDS_OUTPUT}") == project.read(
        f"results/base/{TOP_WORDS_OUTPUT}"
    )

    # 2) Nested project with untracked external accented target
    outer = tmp_path / "outer"
    outer.mkdir()
    subprocess.run(["git", "-C", str(outer), "init", "-q", "-b", "main"], check=True)
    demo = outer / "demo"
    run_command(["snakemolt", "init", str(demo), "--example"], cwd=outer)
    nested_project = WorkflowProject(demo)
    nested_project.snakemolt("new", "base")
    (outer / "shared").mkdir()
    (outer / "shared/città.smk").write_text(
        "#: @module: ext\n\n#: @summary: top 3\n"
        "use rule stats_top_words as stats_top_words_base with:\n    params:\n        n=3\n"
    )
    os.symlink("../../../shared/città.smk", demo / "workflow/rules/base.smk")
    subprocess.run(["git", "-C", str(outer), "add", "demo"], check=True)
    subprocess.run(["git", "-C", str(outer), "-c", "user.name=t", "-c", "user.email=t@t",
                    "commit", "-qm", "init"], check=True)
    nested_project.snakemake("base")
    nested_record = nested_project.run_records("base")[0]
    assert nested_record["git"]["dirty"] is True and nested_record["git"]["patch"]
    nested_patch = demo / "results/base/.runs" / nested_record["git"]["patch"]
    nested_clone_dir = tmp_path / "clone2"
    subprocess.run(["git", "clone", "-q", str(outer), str(nested_clone_dir)], check=True)
    subprocess.run(["git", "-C", str(nested_clone_dir), "apply", "--binary", str(nested_patch)], check=True)
    nested_clone = WorkflowProject(nested_clone_dir / "demo")
    nested_clone.snakemolt("restore", "base")
    nested_clone.snakemake("base")
    assert nested_clone.read(f"results/base/{TOP_WORDS_OUTPUT}") == nested_project.read(
        f"results/base/{TOP_WORDS_OUTPUT}"
    )


def test_multi_checkpoint_records_writers_finished_between_checkpoints(example):
    project = example
    project.append(
        "workflow/rules/count.smk",
        """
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
""",
    )
    project.snakemolt("new", "base")
    project.commit()
    project.snakemake("base", "results/done_two_cp.txt")
    run_record = project.run_records("base")[-1]
    written = {writer["path"] for writer in run_record["writers"]}
    assert "results/mid.txt" in written
    assert "writer state: recorded" in project.snakemolt("trace", "results/base/results/mid.txt").stdout


def test_database_backend_is_refused(example):
    """With it Snakemake writes no lock or metadata files, which protect and describe results."""
    project = example
    project.snakemolt("new", "base")
    project.commit()

    def assert_refused(*options):
        command_result = project.snakemake("base", *options, check=False)
        output = command_result.stdout + command_result.stderr
        assert command_result.returncode != 0 and "--persistence-backend db is not supported" in output
        assert not (project.root / "results/base/results").exists() and project.run_records("base") == []

    assert_refused("--persistence-backend", "db")
    project.append("workflow/profiles/default/config.yaml", "persistence-backend: db\n")
    assert_refused()
    # Snakemake's default, spelled out, wins over the profile
    project.snakemake("base", "--persistence-backend", "file")
    (run_record,) = project.run_records("base")
    assert len(run_record["writers"]) == 5


def test_live_run_without_a_lock_is_protected(example):
    """--nolock leaves no lock file; the run record says that the run is alive."""
    project = example
    project.append(
        "workflow/rules/count.smk",
        """
rule slow:
    output: "results/slow.txt"
    shell: "touch ready && for i in $(seq 300); do [ -f release ] && break; sleep 0.1; done && echo slow > {output}"
""",
    )
    project.snakemolt("new", "base")
    project.commit()
    workdir = project.root / "results/base"

    def start_slow_run():
        driver = subprocess.Popen([sys.executable, "-m", "snakemake", "-c1", "--nolock", "slow"], cwd=workdir,
                                  env=command_environment(), stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        deadline = time.monotonic() + 30
        while not (workdir / "ready").exists() and driver.poll() is None and time.monotonic() < deadline:
            time.sleep(0.1)
        assert (workdir / "ready").exists()
        return driver

    driver = start_slow_run()
    try:
        for command in (("delete", "base", "--workdir"), ("derive", "base", "kid", "--copy")):
            command_result = project.snakemolt(*command, check=False)
            assert command_result.returncode == 2
            assert f"--nolock is in progress in results/base (process {driver.pid}" in command_result.stderr
    finally:
        (workdir / "release").touch()
        driver.wait(timeout=30)
    assert driver.returncode == 0 and (workdir / "results/slow.txt").exists()

    # a killed run also leaves a record that says "running", but its process is gone
    for name in ("ready", "release", "results/slow.txt"):
        (workdir / name).unlink()
    driver = start_slow_run()
    driver.kill()
    driver.wait(timeout=30)
    (workdir / "release").touch()
    assert project.run_records("base")[-1]["outcome"] == "running"
    project.snakemolt("delete", "base", "--workdir")
    assert not workdir.exists()
