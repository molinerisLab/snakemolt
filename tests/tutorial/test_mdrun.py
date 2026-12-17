"""The tutorial runner itself: parsing pages and matching output."""

import os
import sys

import mdrun
import pytest

SAMPLE_PAGE = """# Title

Say hello:

```bash
echo hello
```

```output
hello
```

```bash
# a comment
true
echo one \\
  two
```

<!-- tutorial: fails -->
```bash
false
```

    ```yaml title="config/x.yaml"
    a: 1
    ```

<!-- tutorial: skip -->
```bash
exit 1
```

```text
only shown
```
"""


def write_sample_page(tmp_path, text=SAMPLE_PAGE):
    page_path = tmp_path / "page.md"
    page_path.write_text(text)
    return page_path


def create_tutorial_session(tmp_path, update=False):
    workdir = tmp_path / "work"
    workdir.mkdir()
    env = dict(os.environ, PATH=os.path.dirname(sys.executable) + os.pathsep + os.environ["PATH"])
    return mdrun.TutorialSession(cwd=workdir, env=env, root=workdir, update=update)


def test_parse_steps(tmp_path):
    page = mdrun.parse_page(write_sample_page(tmp_path))
    greeting_block, continued_block, failing_block, file_step = page.steps
    assert (
        greeting_block.commands == ["echo hello"]
        and greeting_block.expected == ["hello"]
        and not greeting_block.fails
    )
    assert continued_block.commands == ["true", "echo one  two"] and continued_block.expected is None
    assert failing_block.commands == ["false"] and failing_block.fails
    assert (
        isinstance(file_step, mdrun.WriteFile)
        and file_step.path == "config/x.yaml"
        and file_step.content == "a: 1\n"
    )
    assert page.tested


def test_not_tested_and_bad_pages(tmp_path):
    assert not mdrun.parse_page(write_sample_page(tmp_path, "<!-- tutorial: not-tested -->\n")).tested
    with pytest.raises(ValueError, match="never closed"):
        mdrun.parse_page(write_sample_page(tmp_path, "```bash\ntrue\n"))
    with pytest.raises(ValueError, match="without a bash block"):
        mdrun.parse_page(write_sample_page(tmp_path, "```output\nout\n```\n"))
    with pytest.raises(ValueError, match="without a bash block"):
        mdrun.parse_page(write_sample_page(tmp_path, "```bash\ntrue\n```\n```text\nx\n```\n```output\nout\n```\n"))
    with pytest.raises(ValueError, match="unknown tutorial directive"):
        mdrun.parse_page(write_sample_page(tmp_path, "<!-- tutorial: maybe -->\n"))


@pytest.mark.parametrize(
    "expected, actual, should_match",
    [
        (["a", "b"], ["a", "b"], True),
        (["a", "b"], ["a", "c"], False),
        (["...", "done"], ["x", "y", "done"], True),
        (["...", "done"], ["done", "more"], False),
        (["a", "...", "z"], ["a", "z"], True),
        (["in .../demo now"], ["in /tmp/x/demo now"], True),
        (["in .../demo now"], ["in /tmp/x/other now"], False),
        (["..."], [], True),
        ([], ["unexpected"], False),
    ],
)
def test_matches(expected, actual, should_match):
    assert mdrun.output_matches(expected, actual) is should_match


def test_normalize():
    assert mdrun.normalize_output("\n  key:\tvalue   x  \n\n") == ["  key: value x"]


def test_run_page_writes_files_and_checks_output(tmp_path):
    session = create_tutorial_session(tmp_path)
    session.run_page(mdrun.parse_page(write_sample_page(tmp_path)))
    assert (session.cwd / "config/x.yaml").read_text() == "a: 1\n"


def test_cd_and_failures_are_reported(tmp_path):
    session = create_tutorial_session(tmp_path)
    (session.cwd / "sub").mkdir()
    session.run_page(
        mdrun.parse_page(write_sample_page(tmp_path, "```bash\ncd sub\npwd\n```\n```output\n.../sub\n```\n"))
    )
    assert session.cwd.name == "sub"
    with pytest.raises(mdrun.StepFailed, match=r"page.md:2: output of `echo no` differs"):
        session.run_page(
            mdrun.parse_page(write_sample_page(tmp_path, "```bash\necho no\n```\n```output\nyes\n```\n"))
        )
    with pytest.raises(mdrun.StepFailed, match="exited 1"):
        session.run_page(mdrun.parse_page(write_sample_page(tmp_path, "```bash\nfalse\n```\n")))
    with pytest.raises(mdrun.StepFailed, match="should fail"):
        session.run_page(
            mdrun.parse_page(write_sample_page(tmp_path, "<!-- tutorial: fails -->\n```bash\ntrue\n```\n"))
        )


def test_update_rewrites_only_mismatched_output(tmp_path):
    text = ("Intro\n\n    ```bash\n    echo one; echo two\n    ```\n\n    ```output\n    TODO\n    ```\n\n"
            "```bash\necho same\n```\n\n```output\nsame\n```\n")
    page = write_sample_page(tmp_path, text)
    session = create_tutorial_session(tmp_path, update=True)
    session.run_page(mdrun.parse_page(page))
    assert session.write_updates() == [page]
    assert page.read_text() == text.replace("    TODO\n", "    one\n    two\n")
