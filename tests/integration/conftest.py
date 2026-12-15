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


def hash_files(root: Path, rels) -> dict[str, str | None]:
    """SHA-256 hex digest per project-relative path (None when absent)."""
    import hashlib

    out: dict[str, str | None] = {}
    for rel in rels:
        p = root / rel
        if p.is_file():
            out[str(rel)] = hashlib.sha256(p.read_bytes()).hexdigest()
        else:
            out[str(rel)] = None
    return out


def snapshot_analysis(p: Proj, name: str, output_rels=("results/stats/top_words.tsv",)) -> dict:
    """Capture effective config, origins, rule chain, script identity and output bytes."""
    import hashlib

    from snakemolt import overrides
    from snakemolt.project import Project
    from snakemolt.resolve import pointer, resolve

    proj = Project(p.root)
    res = resolve(proj, name)
    plan = overrides.plan(proj, res)
    scripts_info = {}
    try:
        from snakemolt import scripts as sm_scripts

        scripts_info = sm_scripts.effective_summary(proj, res, plan)
    except Exception:
        pass
    outputs = {}
    for rel in output_rels:
        f = p.root / "results" / name / rel
        outputs[rel] = f.read_bytes() if f.is_file() else None
    return {
        "name": name,
        "chain": list(res.chain),
        "frozen": res.frozen,
        "parent": res.parent,
        "config": res.config,
        "origins": {pointer(k): v for k, v in sorted(res.origins.items())},
        "versions": {r: [v.name for v in vs] for r, vs in sorted(plan.versions.items())},
        "new_rules": sorted(r for r, _, _ in plan.new_rules),
        "scripts": scripts_info,
        "outputs": outputs,
        "output_hashes": {
            k: hashlib.sha256(v).hexdigest() if v is not None else None for k, v in outputs.items()
        },
    }


def build_reference_tree(p: Proj, *, b_changes: bool = False, c_child: bool = False) -> Proj:
    """Build the reference hierarchy: A -> B -> (C, D, F[frozen] -> G), A -> E, X."""
    p.sm("new", "A")
    p.sm("new", "X")
    p.commit("create roots A and X")
    p.sm("derive", "A", "B")
    p.sm("derive", "A", "E")
    if b_changes:
        p.append("config/B.yaml", "stats:\n  top_n: 3\n")
        p.sm("override", "B", "count_words")
        p.append("workflow/rules/B.smk", "    params:\n        min_length=2,\n")
    p.commit("derive B and E from A")
    p.sm("derive", "B", "C")
    p.sm("derive", "B", "D")
    p.sm("derive", "B", "F")
    p.commit("derive C, D, F from B")
    p.sm("freeze", "F")
    p.commit("freeze F")
    p.sm("derive", "F", "G")
    if c_child:
        p.sm("derive", "C", "H")
    p.commit("derive G from F")
    return p


@pytest.fixture
def ref_tree(example):
    return build_reference_tree(example)
