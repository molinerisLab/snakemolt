import pytest

pytestmark = pytest.mark.integration


@pytest.mark.parametrize("example_flag", [[], ["--example"]])
def test_init_passes_both_checks(init_project, example_flag):
    import shutil
    import subprocess

    project = init_project(*example_flag)
    assert (project.root / "docs/index.md").is_file()
    assert (project.root / "docs/reference/index.md").is_file()
    docs_result = project.snakemolt("docs", "check")
    assert "The generated reference is up to date." in docs_result.stdout
    assert project.snakemolt("check").returncode == 0
    if mkdocs := shutil.which("mkdocs"):
        subprocess.run(
            [mkdocs, "build", "--strict", "-d", str(project.root / ".site")],
            cwd=project.root,
            check=True,
            capture_output=True,
        )


def test_lifecycle_note_build_and_check(example):
    project = example
    project.snakemolt("new", "a")
    project.commit()
    override_output = project.snakemolt("override", "a", "count_words").stdout
    assert "docs/reference/ is now out of date: run 'snakemolt docs build'" in override_output
    docs_result = project.snakemolt("docs", "check", check=False)
    assert docs_result.returncode == 1
    assert "stale: docs/reference/rules/a.md is missing" in docs_result.stdout
    assert (
        "warning: workflow/rules/a.smk:" in docs_result.stdout
        and "the @summary is still a TODO" in docs_result.stdout
    )
    project.snakemolt("docs", "build")
    assert "rules/a.md" in project.read("docs/reference/index.md")
    assert project.snakemolt("docs", "check").returncode == 0


def test_orphans_and_missing_summaries_fail(example):
    project = example
    project.append(
        "workflow/rules/count.smk",
        "\n#: forgotten note\n\nrule extra:\n    output: 'x'\n    shell: 'touch {output}'\n",
    )
    docs_result = project.snakemolt("docs", "build", check=False)
    assert docs_result.returncode == 1
    assert "error: workflow/rules/count.smk:" in docs_result.stdout and "orphaned #: comment" in docs_result.stdout
    assert "rule 'extra' has no @summary" in docs_result.stdout
    assert project.snakemolt("docs", "check", check=False).returncode == 1
