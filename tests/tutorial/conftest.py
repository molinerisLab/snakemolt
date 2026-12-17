import os
import sys
from pathlib import Path

import pytest

TUTORIAL_TEST_DIR = Path(__file__).resolve().parent
sys.path.insert(0, str(TUTORIAL_TEST_DIR))

import mdrun  # noqa: E402

REPOSITORY_ROOT = TUTORIAL_TEST_DIR.parents[1]


def tutorial_environment(session_dir: Path) -> dict:
    bin_dir = session_dir / "bin"
    bin_dir.mkdir()
    launcher = bin_dir / "snakemolt"
    # the checkout's code, whether or not snakemolt is installed
    launcher.write_text(f'#!/bin/sh\nexec "{sys.executable}" -m snakemolt "$@"\n')
    launcher.chmod(0o755)
    gitconfig = session_dir / "gitconfig"
    gitconfig.write_text(
        "[user]\n\tname = Tutorial Reader\n\temail = reader@example.invalid\n"
        "[init]\n\tdefaultBranch = main\n[advice]\n\tdetachedHead = false\n"
    )
    environment = dict(os.environ)
    environment["PATH"] = os.pathsep.join([str(bin_dir), str(Path(sys.executable).parent), environment["PATH"]])
    environment["PYTHONPATH"] = os.pathsep.join([str(REPOSITORY_ROOT / "src"), environment.get("PYTHONPATH", "")])
    environment["GIT_CONFIG_GLOBAL"] = str(gitconfig)
    environment["GIT_CONFIG_NOSYSTEM"] = "1"
    environment["LC_ALL"] = environment["LANG"] = "C"  # English messages and byte-order sorting everywhere
    for variable in ("GIT_AUTHOR_NAME", "GIT_AUTHOR_EMAIL", "GIT_COMMITTER_NAME", "GIT_COMMITTER_EMAIL", "GIT_DIR"):
        environment.pop(variable, None)
    return environment


@pytest.fixture(scope="module")
def session(tmp_path_factory):
    session_dir = tmp_path_factory.mktemp("tutorial")
    workdir = session_dir / "work"
    workdir.mkdir()
    tutorial_session = mdrun.TutorialSession(
        cwd=workdir,
        env=tutorial_environment(session_dir),
        root=workdir,
        update=os.environ.get("SNAKEMOLT_UPDATE_TUTORIAL") == "1",
    )
    tutorial_session.failed = None
    yield tutorial_session
    if tutorial_session.update:
        for updated_page in tutorial_session.write_updates():
            print(f"\nupdated expected output in {updated_page.relative_to(REPOSITORY_ROOT)}")
