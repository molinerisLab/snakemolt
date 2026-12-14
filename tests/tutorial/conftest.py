import os
import sys
from pathlib import Path

import pytest

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))

import mdrun  # noqa: E402

REPO = HERE.parents[1]


def _env(tmp: Path) -> dict:
    shim = tmp / "bin"
    shim.mkdir()
    exe = shim / "snakemolt"
    # the checkout's code, whether or not snakemolt is installed
    exe.write_text(f'#!/bin/sh\nexec "{sys.executable}" -m snakemolt "$@"\n')
    exe.chmod(0o755)
    gitconfig = tmp / "gitconfig"
    gitconfig.write_text(
        "[user]\n\tname = Tutorial Reader\n\temail = reader@example.invalid\n"
        "[init]\n\tdefaultBranch = main\n[advice]\n\tdetachedHead = false\n"
    )
    e = dict(os.environ)
    e["PATH"] = os.pathsep.join([str(shim), str(Path(sys.executable).parent), e["PATH"]])
    e["PYTHONPATH"] = os.pathsep.join([str(REPO / "src"), e.get("PYTHONPATH", "")])
    e["GIT_CONFIG_GLOBAL"] = str(gitconfig)
    e["GIT_CONFIG_NOSYSTEM"] = "1"
    e["LC_ALL"] = e["LANG"] = "C"  # English messages and byte-order sorting everywhere
    for k in ("GIT_AUTHOR_NAME", "GIT_AUTHOR_EMAIL", "GIT_COMMITTER_NAME", "GIT_COMMITTER_EMAIL", "GIT_DIR"):
        e.pop(k, None)
    return e


@pytest.fixture(scope="module")
def session(tmp_path_factory):
    tmp = tmp_path_factory.mktemp("tutorial")
    work = tmp / "work"
    work.mkdir()
    s = mdrun.Session(cwd=work, env=_env(tmp), root=work,
                      update=os.environ.get("SNAKEMOLT_UPDATE_TUTORIAL") == "1")
    s.failed = None
    yield s
    if s.update:
        for p in s.write_updates():
            print(f"\nupdated expected output in {p.relative_to(REPO)}")
