"""``snakemolt check``: everything that can be verified without running Snakemake.

It runs in CI and as an optional pre-commit hook. Each finding is a :class:`Problem`; errors make
the command fail, warnings are printed only.
"""

from __future__ import annotations

import os
import re
from dataclasses import dataclass

from . import gitutil, overrides, schema, scripts, yamlio
from .errors import SnakemoltError
from .naming import check_name
from .project import Project
from .resolve import read_analysis, validate_config_values, resolve
from .txn import interrupted_operations


@dataclass
class Problem:
    where: str
    message: str
    level: str = "error"

    def __str__(self) -> str:
        return f"{self.level}: {self.where}: {self.message}"


def _pins_in_environment(text: str) -> dict[str, str]:
    """``snakemake`` / ``snakemolt`` pins written as ``name ==X`` (or ``snakemake-minimal``), or
    snakemolt installed from Git at a version tag: ``snakemolt @ git+<url>@vX``."""
    found = {}
    for name, key in (("snakemake-minimal", "snakemake"), ("snakemake", "snakemake"), ("snakemolt", "snakemolt")):
        match = re.search(rf"^\s*-\s*{re.escape(name)}\s*==\s*([^\s#]+)", text, re.M)
        if match and key not in found:
            found[key] = match.group(1)
    match = re.search(r"""^\s*-\s*["']?snakemolt\s*@\s*git\+\S+?@v?([0-9][^\s"'#@]*)""", text, re.M)
    if match and "snakemolt" not in found:
        found["snakemolt"] = match.group(1)
    return found


def check_submodules(project: Project) -> list[Problem]:
    try:
        gitutil.refuse_submodules(project.root)
    except SnakemoltError as e:
        return [Problem("git", str(e))]
    return []


def check_settings(project: Project) -> list[Problem]:
    problems_found: list[Problem] = []
    where = project.rel(project.settings_file)
    try:
        settings = project.settings()
    except Exception as e:  # tomllib error
        return [Problem(where, f"cannot be read: {e}")]
    pins = {package: (settings.get(package) or {}).get("version") for package in ("snakemolt", "snakemake")}
    for package, pinned_version in pins.items():
        if not pinned_version:
            problems_found.append(Problem(where, f"[{package}] version is not set."))
    environment_file = project.root / "environment.yaml"
    if not environment_file.is_file():
        problems_found.append(
            Problem("environment.yaml", "is missing; it pins the versions that run the project.", "warning")
        )
    else:
        env_pins = _pins_in_environment(environment_file.read_text())
        for package, pinned_version in pins.items():
            if pinned_version and env_pins.get(package) != pinned_version:
                problems_found.append(
                    Problem(
                        "environment.yaml",
                        f"pins {package} {env_pins.get(package) or '(nothing)'} but {where} pins {pinned_version}; keep them equal.",
                    )
                )
    from .layer import check_versions

    try:
        check_versions(project)
    except SnakemoltError as e:
        problems_found.append(Problem("environment", str(e)))
    return problems_found


def check_defaults(project: Project, composed: dict) -> list[Problem]:
    """``config/defaults.yaml`` alone must satisfy the full schema: every key has a default."""
    where = project.rel(project.defaults_file)
    if not project.defaults_file.is_file():
        return [Problem(where, "is missing.")]
    try:
        defaults = yamlio.load(project.defaults_file)
        validate_config_values(defaults, where)
        return [Problem(where, message) for message in schema.problems(defaults, composed)]
    except SnakemoltError as e:
        return [Problem(where, str(e))]


def check_analysis(project: Project, name: str, composed: dict | None, defaults: dict) -> list[Problem]:
    where = f"analysis {name}"
    try:
        check_name(name)
        analysis_file = read_analysis(project, name)
        resolved = resolve(project, name)
    except SnakemoltError as e:
        return [Problem(where, str(e))]
    problems_found: list[Problem] = []
    if composed is not None:
        try:
            problems_found += [
                Problem(where, message) for message in schema.problems(resolved.config, composed, defaults)
            ]
        except SnakemoltError as e:
            problems_found.append(Problem("schema", str(e)))
    # Check links once per path in check_ignored, even when resolution fails.
    plan = overrides.analyze(overrides.chain_files(project, resolved), project=project)
    problems_found += [Problem(where, message) for message in plan.problems]
    rules = project.rules_file(name)
    if rules.is_file():
        text = rules.read_text()
        starts = sum(line.startswith(overrides.FROZEN_BLOCK_START) for line in text.splitlines())
        ends = sum(line.startswith(overrides.FROZEN_BLOCK_END) for line in text.splitlines())
        if starts != ends:
            problems_found.append(Problem(project.rel(rules), f"{starts} copied-block start(s) but {ends} end(s)."))
    problems_found += check_lineage(project, name, analysis_file)
    problems_found += [Problem(where, e) for e in scripts.check_analysis_scripts(project, name, resolved, plan)]
    return problems_found


def check_lineage(project: Project, name: str, analysis_file) -> list[Problem]:
    from . import lineage

    lineage_path = project.lineage_file(name)
    where = project.rel(lineage_path)
    try:
        data = lineage.load(project, name)
    except SnakemoltError as e:
        return [Problem(where, str(e))]
    if data is None:
        if analysis_file.parent:
            return [Problem(
                f"analysis {name}",
                f"has parent {analysis_file.parent} but no {where}: it was not made with 'snakemolt derive', "
                "so promote has no baseline to compare against.",
                "warning",
            )]
        return []
    problems_found = []
    if data.get("analysis") != name:
        problems_found.append(Problem(where, f"is about analysis {data.get('analysis')!r}, not {name!r}."))
    derived_from = (data.get("derived") or {}).get("parent")
    if analysis_file.frozen:
        if derived_from and analysis_file.frozen_from != derived_from:
            problems_found.append(
                Problem(
                    f"analysis {name}",
                    f"is frozen from {analysis_file.frozen_from!r}, but {where} says it was derived from "
                    f"{derived_from!r}.",
                )
            )
    elif analysis_file.parent != derived_from:
        current_parent = f"parent {analysis_file.parent!r}" if analysis_file.parent else "no parent"
        problems_found.append(
            Problem(
                f"analysis {name}",
                f"has {current_parent}, but {where} says it was derived from {derived_from!r} "
                "(re-parenting is not supported; restore 'parent:').",
            )
        )
    return problems_found


def check_workdirs(project: Project, analyses: list[str]) -> list[Problem]:
    problems_found: list[Problem] = []
    results = project.results_dir
    if not results.is_dir():
        return problems_found
    for workdir in sorted(results.iterdir()):
        if workdir.name.startswith(".") or not workdir.is_dir():
            continue
        where = project.rel(workdir)
        if workdir.name not in analyses:
            if (workdir / "config.yaml").is_symlink() or (workdir / "workflow").is_symlink():
                from .variants import checkout_for
                from .naming import NAME_RE, RESERVED_NAMES

                if (NAME_RE.fullmatch(workdir.name) and workdir.name not in RESERVED_NAMES
                        and checkout_for(project, workdir.name) != project):
                    continue
                problems_found.append(
                    Problem(
                        where,
                        f"is a working directory of no analysis (config/{workdir.name}.yaml does not exist).",
                        "warning",
                    )
                )
            continue
        expect = project.workdir_links(workdir.name)
        expect.pop("modifications.smk", None)
        for link, target in expect.items():
            link_path = workdir / link
            if not link_path.is_symlink() or os.readlink(link_path) != target:
                problems_found.append(Problem(f"{where}/{link}", f"should be a link to {target}."))
        modifications_link = workdir / "modifications.smk"
        if project.rules_file(workdir.name).is_file() and not modifications_link.is_symlink():
            problems_found.append(
                Problem(
                    f"{where}/modifications.smk",
                    f"is missing (a link to ../../workflow/rules/{workdir.name}.smk).",
                    "warning",
                )
            )
    return problems_found


def check_redefined_names(project: Project, analyses: list[str]) -> list[Problem]:
    problems_found = []
    for name in analyses:
        where = project.rel(project.rules_file(name))
        try:
            resolved = resolve(project, name)
        except SnakemoltError:
            continue  # reported by check_analysis
        try:
            redefined = overrides.redefined_names(project, resolved)
        except SnakemoltError as e:
            problems_found.append(Problem(where, f"could not compare its Python names: {e}", "warning"))
            continue
        problems_found += [
            Problem(
                where,
                f"defines {redefined_name!r} differently than {file}. In {name}, rules from that file may use "
                "this definition. Rename it if that is not intended.",
                "warning",
            )
            for redefined_name, file in redefined.items()
        ]
    return problems_found


def check_orphan_lineage(project: Project, analyses: list[str]) -> list[Problem]:
    if not project.lineage_dir.is_dir():
        return []
    return [
        Problem(
            project.rel(lineage_path),
            f"belongs to no analysis (config/{lineage_path.stem}.yaml does not exist).",
            "warning",
        )
        for lineage_path in sorted(project.lineage_dir.glob("*.yaml"))
        if lineage_path.stem not in analyses
    ]


def check_orphan_scripts(project: Project, analyses: list[str]) -> list[Problem]:
    base = project.analysis_scripts_dir
    if not os.path.lexists(base):
        return []
    if base.is_symlink():
        return [Problem(project.rel(base), "is a symlink; workflow/analysis_scripts must be a real directory.")]
    if not base.is_dir():
        return []
    problems_found: list[Problem] = []
    for scripts_dir in sorted(base.iterdir()):
        if scripts_dir.name.startswith("."):
            continue
        if scripts_dir.name not in analyses:
            problems_found.append(
                Problem(
                    project.rel(scripts_dir),
                    f"belongs to no analysis (config/{scripts_dir.name}.yaml does not exist).",
                    "warning",
                )
            )
            continue
        try:
            _managed, unmanaged = scripts.managed_files_of(project, scripts_dir.name)
        except SnakemoltError as e:
            problems_found.append(Problem(project.rel(scripts_dir), str(e)))
            continue
        for unmanaged_path in unmanaged:
            problems_found.append(
                Problem(
                    project.rel(unmanaged_path),
                    "is not listed in manifest.yaml (unmanaged file under analysis_scripts).",
                    "warning",
                )
            )
    return problems_found


def check_ignored(project: Project, analyses: list[str]) -> list[Problem]:
    """Analysis files (and symlink targets) that Git ignores, or symlinks that are broken or leave the repo."""
    files = [project.settings_file, project.defaults_file]
    for name in analyses:
        files += [project.analysis_file(name), project.rules_file(name), project.lineage_file(name)]
        try:
            managed, _unmanaged = scripts.managed_files_of(project, name)
            files += managed
        except SnakemoltError:
            manifest_path = project.scripts_manifest(name)
            if os.path.lexists(manifest_path):
                files.append(manifest_path)
    present = [tracked_path for tracked_path in files if tracked_path.exists() or tracked_path.is_symlink()]
    problems_found: list[Problem] = []
    if not gitutil.is_repo(project.root):
        for tracked_path in present:
            if tracked_path.is_symlink() and not tracked_path.exists():
                rel = project.rel(tracked_path)
                problems_found.append(
                    Problem(
                        rel,
                        f"is a broken symlink (points to {os.readlink(tracked_path)!r}, which does not exist).",
                    )
                )
        return problems_found
    try:
        for path, kind, detail in gitutil.link_problems(project.root, present):
            if kind == "broken":
                problems_found.append(
                    Problem(
                        path,
                        f"is a broken symlink (points to {detail!r}, which does not exist)."
                        if detail
                        else "is a broken symlink.",
                    )
                )
            elif kind == "loop":
                problems_found.append(Problem(path, "is a symlink loop."))
            elif kind == "outside":
                problems_found.append(
                    Problem(
                        path,
                        f"is a symlink pointing outside the Git repository ({detail}), so a clone of the "
                        "project cannot read it.",
                    )
                )
        hidden = gitutil.ignored(project.root, present, follow_links=True)
    except SnakemoltError as e:
        problems_found.append(Problem("git", f"could not ask Git which files it ignores: {e}", "warning"))
        return problems_found
    problems_found += [
        Problem(
            path,
            f"is ignored by Git ({rule}), so no commit contains it: a clone of the "
            "project runs differently. Change the ignore rule and commit the file.",
        )
        for path, rule in hidden
    ]
    return problems_found


def check(project: Project) -> list[Problem]:
    problems_found = [Problem("project", message) for message in interrupted_operations(project)]
    problems_found += check_submodules(project)
    problems_found += check_settings(project)
    composed = None
    try:
        composed = schema.compose(project)
    except SnakemoltError as e:
        problems_found.append(Problem("schema", str(e)))
    if composed is not None:
        problems_found += check_defaults(project, composed)
    try:
        defaults = yamlio.load(project.defaults_file) if project.defaults_file.is_file() else {}
    except SnakemoltError:
        defaults = {}
    analyses = project.analyses()
    for name in analyses:
        problems_found += check_analysis(project, name, composed, defaults)
    problems_found += check_redefined_names(project, analyses)
    problems_found += check_orphan_lineage(project, analyses)
    problems_found += check_orphan_scripts(project, analyses)
    problems_found += check_workdirs(project, analyses)
    problems_found += check_ignored(project, analyses)
    return problems_found


def errors(problems: list[Problem]) -> list[Problem]:
    return [problem for problem in problems if problem.level == "error"]


__all__ = ["Problem", "check", "errors"]
