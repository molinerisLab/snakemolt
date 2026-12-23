import os
import subprocess
import sys
from pathlib import Path

import pytest

SOURCE_DIR = Path(__file__).resolve().parents[2] / "src"


def command_environment():
    environment = dict(os.environ)
    environment["PYTHONPATH"] = str(SOURCE_DIR) + os.pathsep + environment.get("PYTHONPATH", "")
    environment["PATH"] = str(Path(sys.executable).parent) + os.pathsep + environment["PATH"]
    environment.setdefault("GIT_AUTHOR_NAME", "t")
    environment.setdefault("GIT_AUTHOR_EMAIL", "t@t")
    environment.setdefault("GIT_COMMITTER_NAME", "t")
    environment.setdefault("GIT_COMMITTER_EMAIL", "t@t")
    return environment


def run_command(command, cwd, check=True, extra_env=None):
    environment = command_environment()
    environment.update(extra_env or {})
    command_result = subprocess.run(command, cwd=cwd, capture_output=True, text=True, env=environment)
    if check and command_result.returncode != 0:
        raise AssertionError(
            f"{command} failed ({command_result.returncode}):\n{command_result.stdout}\n{command_result.stderr}"
        )
    return command_result


class WorkflowProject:
    def __init__(self, root: Path):
        self.root = root

    def snakemolt(self, *args, check=True, extra_env=None):
        return run_command([sys.executable, "-m", "snakemolt", *args], self.root, check, extra_env)

    def snakemolt_from(self, relative_path, *args, check=True, extra_env=None):
        """Run snakemolt from a subdirectory of the project (no -C)."""
        return run_command([sys.executable, "-m", "snakemolt", *args], self.root / relative_path, check, extra_env)

    def snakemake(self, analysis, *args, check=True, extra_env=None):
        return run_command(
            [sys.executable, "-m", "snakemake", "-c1", *args],
            self.root / "results" / analysis,
            check,
            extra_env,
        )

    def git(self, *args):
        return run_command(["git", *args], self.root).stdout

    def commit(self, message="wip"):
        self.git("add", "-A")
        return run_command(["git", "commit", "-qm", message, "--allow-empty"], self.root)

    def write(self, relative_path, text):
        file_path = self.root / relative_path
        file_path.parent.mkdir(parents=True, exist_ok=True)
        file_path.write_text(text)

    def append(self, relative_path, text):
        with open(self.root / relative_path, "a") as stream:
            stream.write(text)

    def read(self, relative_path):
        return (self.root / relative_path).read_text()

    def run_records(self, analysis):
        from snakemolt import runs, yamlio

        return [yamlio.load(record_path) for record_path in runs.list_records(self.root / "results" / analysis)]


@pytest.fixture
def example(tmp_path):
    root = tmp_path / "proj"
    run_command([sys.executable, "-m", "snakemolt", "init", str(root), "--example"], tmp_path)
    project = WorkflowProject(root)
    project.commit("skeleton")
    return project


@pytest.fixture
def base(example):
    """The example with one analysis, ``base``, created, committed and run."""
    example.snakemolt("new", "base")
    example.commit("base")
    example.snakemolt("run", "base", "-c1")
    return example


def open_workspace(project, name="trial"):
    return WorkflowProject(project.root / "worktrees" / name)


def planned(project, analysis):
    """What Snakemake would do now for an analysis."""
    preview = project.snakemolt("run", analysis, "-n")
    return preview.stdout + preview.stderr


@pytest.fixture
def init_project(tmp_path):
    """``init_project(*flags)``: a fresh ``snakemolt init`` project (not committed)."""

    def _init(*flags):
        root = tmp_path / "proj"
        run_command([sys.executable, "-m", "snakemolt", "init", str(root), *flags], tmp_path)
        return WorkflowProject(root)

    return _init


def hash_files(root: Path, relative_paths) -> dict[str, str | None]:
    """SHA-256 hex digest per project-relative path (None when absent)."""
    import hashlib

    file_hashes: dict[str, str | None] = {}
    for relative_path in relative_paths:
        file_path = root / relative_path
        if file_path.is_file():
            file_hashes[str(relative_path)] = hashlib.sha256(file_path.read_bytes()).hexdigest()
        else:
            file_hashes[str(relative_path)] = None
    return file_hashes


def snapshot_analysis(project: WorkflowProject, name: str, output_rels=("results/stats/top_words.tsv",)) -> dict:
    """Capture effective config, origins, rule chain, script identity and output bytes."""
    import hashlib

    from snakemolt import overrides
    from snakemolt.project import Project
    from snakemolt.resolve import pointer, resolve

    project_model = Project(project.root)
    resolved = resolve(project_model, name)
    plan = overrides.plan(project_model, resolved)
    scripts_info = {}
    try:
        from snakemolt import scripts as sm_scripts

        scripts_info = sm_scripts.effective_summary(project_model, resolved, plan)
    except Exception:
        pass
    outputs = {}
    for relative_path in output_rels:
        output_path = project.root / "results" / name / relative_path
        outputs[relative_path] = output_path.read_bytes() if output_path.is_file() else None
    return {
        "name": name,
        "chain": list(resolved.chain),
        "frozen": resolved.frozen,
        "parent": resolved.parent,
        "config": resolved.config,
        "origins": {pointer(key_path): origin for key_path, origin in sorted(resolved.origins.items())},
        "versions": {
            rule_name: [version.name for version in versions]
            for rule_name, versions in sorted(plan.versions.items())
        },
        "new_rules": sorted(rule_name for rule_name, _, _ in plan.new_rules),
        "scripts": scripts_info,
        "outputs": outputs,
        "output_hashes": {
            output_name: hashlib.sha256(output_bytes).hexdigest() if output_bytes is not None else None
            for output_name, output_bytes in outputs.items()
        },
    }


def build_reference_tree(
    project: WorkflowProject, *, b_changes: bool = False, c_child: bool = False
) -> WorkflowProject:
    """Build the reference hierarchy: A -> B -> (C, D, F[frozen] -> G), A -> E, X."""
    project.snakemolt("new", "A")
    project.snakemolt("new", "X")
    project.commit("create roots A and X")
    project.snakemolt("derive", "A", "B")
    project.snakemolt("derive", "A", "E")
    if b_changes:
        project.append("config/B.yaml", "stats:\n  top_n: 3\n")
        project.snakemolt("override", "B", "count_words")
        project.append("workflow/rules/B.smk", "    params:\n        min_length=2,\n")
    project.commit("derive B and E from A")
    project.snakemolt("derive", "B", "C")
    project.snakemolt("derive", "B", "D")
    project.snakemolt("derive", "B", "F")
    project.commit("derive C, D, F from B")
    project.snakemolt("freeze", "F")
    project.commit("freeze F")
    project.snakemolt("derive", "F", "G")
    if c_child:
        project.snakemolt("derive", "C", "H")
    project.commit("derive G from F")
    return project


@pytest.fixture
def ref_tree(example):
    return build_reference_tree(example)
