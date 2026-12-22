"""A project's own onstart, onsuccess and onerror next to Snakemolt's run records."""

import pytest

pytestmark = pytest.mark.integration

HANDLERS = """
onstart:
    open("handlers.txt", "a").write(f"start {bool(log)}\\n")

onsuccess:
    open("handlers.txt", "a").write(f"success {bool(log)}\\n")

onerror:
    open("handlers.txt", "a").write(f"error {bool(log)}\\n")
"""


def add_to_snakefile(project, text, position):
    """Add text to the Snakefile, before or after its last line, ``SM.finalize()``."""
    snakefile_text = project.read("workflow/Snakefile")
    assert snakefile_text.count("SM.finalize()") == 1
    if position == "before finalize":
        snakefile_text = snakefile_text.replace("SM.finalize()", text + "\nSM.finalize()")
    else:
        snakefile_text += text
    project.write("workflow/Snakefile", snakefile_text)


@pytest.mark.parametrize("position", ["before finalize", "after finalize"])
def test_project_handlers_and_run_records_both_work(example, position):
    project = example
    add_to_snakefile(project, HANDLERS, position)
    project.snakemolt("new", "base")
    project.commit()

    project.snakemake("base", "-n")
    assert not (project.root / "results/base/handlers.txt").exists()

    project.snakemake("base")
    assert project.read("results/base/handlers.txt") == "start True\nsuccess True\n"
    (run_record,) = project.run_records("base")
    assert run_record["outcome"] == "succeeded" and len(run_record["writers"]) == 5

    count_rules = project.read("workflow/rules/count.smk")
    project.write("workflow/rules/count.smk", count_rules.replace('"awk -v m=', '"exit 1; awk -v m='))
    assert project.snakemake("base", "-F", check=False).returncode != 0
    assert project.read("results/base/handlers.txt") == "start True\nsuccess True\nstart True\nerror True\n"
    assert sorted(record["outcome"] for record in project.run_records("base")) == ["failed", "succeeded"]


def test_handler_that_raises_keeps_the_records_right(example):
    project = example
    add_to_snakefile(project, 'onsuccess:\n    raise ValueError("no mail server")\n', "before finalize")
    project.snakemolt("new", "base")
    project.commit()
    assert project.snakemake("base", check=False).returncode != 0
    assert [record["outcome"] for record in project.run_records("base")] == ["succeeded"]

    # an onstart that stops the run: no job ran, so there is nothing to record
    add_to_snakefile(project, 'onstart:\n    raise ValueError("not today")\n', "before finalize")
    command_result = project.snakemake("base", "-F", check=False)
    assert command_result.returncode != 0 and "not today" in command_result.stdout + command_result.stderr
    assert len(project.run_records("base")) == 1


def test_no_hooks_warns_once_that_nothing_is_recorded(example):
    project = example
    # Snakemake runs a run: job in a process of its own, always with --no-hooks
    add_to_snakefile(project, 'rule own_process:\n    output: "own.txt"\n    run: open(output[0], "w").close()\n',
                     "before finalize")
    project.snakemolt("new", "base")
    project.commit()
    assert "not be recorded" not in project.snakemake("base", "-n", "--no-hooks", "own.txt").stderr
    command_result = project.snakemake("base", "--no-hooks", "own.txt")
    assert command_result.stderr.count("this run will not be recorded") == 1
    assert project.run_records("base") == []
