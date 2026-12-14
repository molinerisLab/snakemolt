import os
import subprocess
import sys
from pathlib import Path

import pytest

SRC = Path(__file__).resolve().parents[2] / "src"


def env():
    e = dict(os.environ)
    e["PYTHONPATH"] = str(SRC) + os.pathsep + e.get("PYTHONPATH", "")
    e["PATH"] = str(Path(sys.executable).parent) + os.pathsep + e["PATH"]
    e.setdefault("GIT_AUTHOR_NAME", "t")
    e.setdefault("GIT_AUTHOR_EMAIL", "t@t")
    e.setdefault("GIT_COMMITTER_NAME", "t")
    e.setdefault("GIT_COMMITTER_EMAIL", "t@t")
    return e


def run(cmd, cwd, check=True, extra_env=None):
    e = env()
    e.update(extra_env or {})
    r = subprocess.run(cmd, cwd=cwd, capture_output=True, text=True, env=e)
    if check and r.returncode != 0:
        raise AssertionError(f"{cmd} failed ({r.returncode}):\n{r.stdout}\n{r.stderr}")
    return r


class Proj:
    def __init__(self, root: Path):
        self.root = root

    def sm(self, *args, check=True, extra_env=None):
        return run([sys.executable, "-m", "snakemolt", *args], self.root, check, extra_env)

    def sm_in(self, rel, *args, check=True, extra_env=None):
        """Run snakemolt from a subdirectory of the project (no -C)."""
        return run([sys.executable, "-m", "snakemolt", *args], self.root / rel, check, extra_env)

    def snakemake(self, analysis, *args, check=True, extra_env=None):
        return run([sys.executable, "-m", "snakemake", "-c1", *args], self.root / "results" / analysis, check, extra_env)

    def git(self, *args):
        return run(["git", *args], self.root).stdout

    def commit(self, msg="wip"):
        self.git("add", "-A")
        return run(["git", "commit", "-qm", msg, "--allow-empty"], self.root)

    def write(self, rel, text):
        p = self.root / rel
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text(text)

    def append(self, rel, text):
        with open(self.root / rel, "a") as f:
            f.write(text)

    def read(self, rel):
        return (self.root / rel).read_text()

    def records(self, analysis):
        from snakemolt import runs, yamlio

        return [yamlio.load(p) for p in runs.list_records(self.root / "results" / analysis)]


@pytest.fixture
def example(tmp_path):
    root = tmp_path / "proj"
    run([sys.executable, "-m", "snakemolt", "init", str(root), "--example"], tmp_path)
    p = Proj(root)
    p.commit("skeleton")
    return p


@pytest.fixture
def init_project(tmp_path):
    """``init_project(*flags)``: a fresh ``snakemolt init`` project (not committed)."""

    def _init(*flags):
        root = tmp_path / "proj"
        run([sys.executable, "-m", "snakemolt", "init", str(root), *flags], tmp_path)
        return Proj(root)

    return _init
