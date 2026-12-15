import pytest

pytestmark = pytest.mark.integration


@pytest.mark.parametrize("example_flag", [[], ["--example"]])
def test_init_passes_both_checks(init_project, example_flag):
    import shutil
    import subprocess

    p = init_project(*example_flag)
    assert (p.root / "docs/index.md").is_file()
    assert (p.root / "docs/reference/index.md").is_file()
    r = p.sm("docs", "check")
    assert "The generated reference is up to date." in r.stdout
    assert p.sm("check").returncode == 0
    if mkdocs := shutil.which("mkdocs"):
        subprocess.run([mkdocs, "build", "--strict", "-d", str(p.root / ".site")], cwd=p.root, check=True,
                       capture_output=True)


def test_lifecycle_note_build_and_check(example):
    p = example
    p.sm("new", "a")
    p.commit()
    out = p.sm("override", "a", "count_words").stdout
    assert "docs/reference/ is now out of date: run 'snakemolt docs build'" in out
    r = p.sm("docs", "check", check=False)
    assert r.returncode == 1
    assert "stale: docs/reference/rules/a.md is missing" in r.stdout
    assert "warning: workflow/rules/a.smk:" in r.stdout and "the @summary is still a TODO" in r.stdout
    p.sm("docs", "build")
    assert "rules/a.md" in p.read("docs/reference/index.md")
    assert p.sm("docs", "check").returncode == 0


def test_orphans_and_missing_summaries_fail(example):
    p = example
    p.append("workflow/rules/count.smk", "\n#: forgotten note\n\nrule extra:\n    output: 'x'\n    shell: 'touch {output}'\n")
    r = p.sm("docs", "build", check=False)
    assert r.returncode == 1
    assert "error: workflow/rules/count.smk:" in r.stdout and "orphaned #: comment" in r.stdout
    assert "rule 'extra' has no @summary" in r.stdout
    assert p.sm("docs", "check", check=False).returncode == 1
