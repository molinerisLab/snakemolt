"""The tutorial runner itself: parsing pages and matching output."""

import os
import sys

import mdrun
import pytest

PAGE = '''# Title

```console
$ echo hello
hello
$ true
```

<!-- tutorial: fails -->
```console
$ false
```

    ```yaml title="config/x.yaml"
    a: 1
    ```

<!-- tutorial: skip -->
```console
$ exit 1
```

```text
only shown
```
'''


def _page(tmp_path, text=PAGE):
    p = tmp_path / "page.md"
    p.write_text(text)
    return p


def _session(tmp_path, update=False):
    work = tmp_path / "work"
    work.mkdir()
    env = dict(os.environ, PATH=os.path.dirname(sys.executable) + os.pathsep + os.environ["PATH"])
    return mdrun.Session(cwd=work, env=env, root=work, update=update)


def test_parse_steps(tmp_path):
    page = mdrun.parse(_page(tmp_path))
    kinds = [(type(s).__name__, getattr(s, "cmd", getattr(s, "path", None))) for s in page.steps]
    assert kinds == [("Command", "echo hello"), ("Command", "true"), ("Command", "false"),
                     ("WriteFile", "config/x.yaml")]
    hello, true, false, write = page.steps
    assert hello.expected == ["hello"] and true.expected == [] and false.fails
    assert write.content == "a: 1\n"
    assert page.tested


def test_not_tested_and_bad_pages(tmp_path):
    assert not mdrun.parse(_page(tmp_path, "<!-- tutorial: not-tested -->\n")).tested
    with pytest.raises(ValueError, match="never closed"):
        mdrun.parse(_page(tmp_path, "```console\n$ true\n"))
    with pytest.raises(ValueError, match="must start"):
        mdrun.parse(_page(tmp_path, "```console\nout\n```\n"))
    with pytest.raises(ValueError, match="unknown tutorial directive"):
        mdrun.parse(_page(tmp_path, "<!-- tutorial: maybe -->\n"))


@pytest.mark.parametrize("expected, actual, ok", [
    (["a", "b"], ["a", "b"], True),
    (["a", "b"], ["a", "c"], False),
    (["...", "done"], ["x", "y", "done"], True),
    (["...", "done"], ["done", "more"], False),
    (["a", "...", "z"], ["a", "z"], True),
    (["in .../demo now"], ["in /tmp/x/demo now"], True),
    (["in .../demo now"], ["in /tmp/x/other now"], False),
    (["..."], [], True),
    ([], ["unexpected"], False),
])
def test_matches(expected, actual, ok):
    assert mdrun.matches(expected, actual) is ok


def test_normalize():
    assert mdrun.normalize("\n  key:\tvalue   x  \n\n") == ["  key: value x"]


def test_run_page_writes_files_and_checks_output(tmp_path):
    s = _session(tmp_path)
    s.run_page(mdrun.parse(_page(tmp_path)))
    assert (s.cwd / "config/x.yaml").read_text() == "a: 1\n"


def test_cd_and_failures_are_reported(tmp_path):
    s = _session(tmp_path)
    (s.cwd / "sub").mkdir()
    s.run_page(mdrun.parse(_page(tmp_path, "```console\n$ cd sub\n$ pwd\n.../sub\n```\n")))
    assert s.cwd.name == "sub"
    with pytest.raises(mdrun.StepFailed, match=r"page.md:2: output of `echo no` differs"):
        s.run_page(mdrun.parse(_page(tmp_path, "```console\n$ echo no\nyes\n```\n")))
    with pytest.raises(mdrun.StepFailed, match="exited 1"):
        s.run_page(mdrun.parse(_page(tmp_path, "```console\n$ false\n```\n")))
    with pytest.raises(mdrun.StepFailed, match="should fail"):
        s.run_page(mdrun.parse(_page(tmp_path, "<!-- tutorial: fails -->\n```console\n$ true\n```\n")))


def test_update_rewrites_only_mismatched_output(tmp_path):
    text = "Intro\n\n    ```console\n    $ echo one; echo two\n    TODO\n    $ echo same\n    same\n    ```\n"
    page = _page(tmp_path, text)
    s = _session(tmp_path, update=True)
    s.run_page(mdrun.parse(page))
    assert s.write_updates() == [page]
    assert page.read_text() == text.replace("    TODO\n", "    one\n    two\n")
