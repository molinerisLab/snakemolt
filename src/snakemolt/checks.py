"""``snakemolt check``: everything that can be verified without running Snakemake.

It runs in CI and as an optional pre-commit hook. Each finding is a :class:`Problem`; errors make
the command fail, warnings are printed only.
"""

from __future__ import annotations

import os
import re
from dataclasses import dataclass

from . import overrides, schema, scripts, yamlio
from .errors import SnakemoltError
from .naming import check_name
from .project import Project
from .resolve import read_analysis, validate_config_values, resolve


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
        m = re.search(rf"^\s*-\s*{re.escape(name)}\s*==\s*([^\s#]+)", text, re.M)
        if m and key not in found:
            found[key] = m.group(1)
    m = re.search(r"""^\s*-\s*["']?snakemolt\s*@\s*git\+\S+?@v?([0-9][^\s"'#@]*)""", text, re.M)
    if m and "snakemolt" not in found:
        found["snakemolt"] = m.group(1)
    return found


def check_settings(project: Project) -> list[Problem]:
    out: list[Problem] = []
    where = project.rel(project.settings_file)
    try:
        settings = project.settings()
    except Exception as e:  # tomllib error
        return [Problem(where, f"cannot be read: {e}")]
    pins = {k: (settings.get(k) or {}).get("version") for k in ("snakemolt", "snakemake")}
    for k, v in pins.items():
        if not v:
            out.append(Problem(where, f"[{k}] version is not set."))
    env = project.root / "environment.yaml"
    if not env.is_file():
        out.append(Problem("environment.yaml", "is missing; it pins the versions that run the project.", "warning"))
    else:
        env_pins = _pins_in_environment(env.read_text())
        for k, v in pins.items():
            if v and env_pins.get(k) != v:
                out.append(Problem(
                    "environment.yaml",
                    f"pins {k} {env_pins.get(k) or '(nothing)'} but {where} pins {v}; keep them equal.",
                ))
    from .layer import check_versions

    try:
        check_versions(project)
    except SnakemoltError as e:
        out.append(Problem("environment", str(e)))
    return out


def check_defaults(project: Project, composed: dict) -> list[Problem]:
    """``config/defaults.yaml`` alone must satisfy the full schema: every key has a default."""
    where = project.rel(project.defaults_file)
    if not project.defaults_file.is_file():
        return [Problem(where, "is missing.")]
    try:
        defaults = yamlio.load(project.defaults_file)
        validate_config_values(defaults, where)
        return [Problem(where, p) for p in schema.problems(defaults, composed)]
    except SnakemoltError as e:
        return [Problem(where, str(e))]


def check_analysis(project: Project, name: str, composed: dict | None, defaults: dict) -> list[Problem]:
    where = f"analysis {name}"
    try:
        check_name(name)
        own = read_analysis(project, name)
        res = resolve(project, name)
    except SnakemoltError as e:
        return [Problem(where, str(e))]
    out: list[Problem] = []
    if composed is not None:
        try:
            out += [Problem(where, p) for p in schema.problems(res.config, composed, defaults)]
        except SnakemoltError as e:
            out.append(Problem("schema", str(e)))
    # Check links once per path in check_ignored, even when resolution fails.
    plan = overrides.analyze(overrides.chain_files(project, res), project=project)
    out += [Problem(where, p) for p in plan.problems]
    rules = project.rules_file(name)
    if rules.is_file():
        text = rules.read_text()
        starts = sum(l.startswith(overrides.FROZEN_BLOCK_START) for l in text.splitlines())
        ends = sum(l.startswith(overrides.FROZEN_BLOCK_END) for l in text.splitlines())
        if starts != ends:
            out.append(Problem(project.rel(rules), f"{starts} copied-block start(s) but {ends} end(s)."))
    out += check_lineage(project, name, own)
    out += [Problem(where, e) for e in scripts.check_analysis_scripts(project, name, res, plan)]
    return out


def check_lineage(project: Project, name: str, own) -> list[Problem]:
    from . import lineage

    lf = project.lineage_file(name)
    where = project.rel(lf)
    try:
        data = lineage.load(project, name)
    except SnakemoltError as e:
        return [Problem(where, str(e))]
    if data is None:
        if own.parent:
            return [Problem(
                f"analysis {name}",
                f"has parent {own.parent} but no {where}: it was not made with 'snakemolt derive', "
                "so promote has no baseline to compare against.",
                "warning",
            )]
        return []
    out = []
    if data.get("analysis") != name:
        out.append(Problem(where, f"is about analysis {data.get('analysis')!r}, not {name!r}."))
    derived_from = (data.get("derived") or {}).get("parent")
    if own.frozen:
        if derived_from and own.frozen_from != derived_from:
            out.append(Problem(
                f"analysis {name}",
                f"is frozen from {own.frozen_from!r}, but {where} says it was derived from {derived_from!r}.",
            ))
    elif own.parent != derived_from:
        now = f"parent {own.parent!r}" if own.parent else "no parent"
        out.append(Problem(
            f"analysis {name}",
            f"has {now}, but {where} says it was derived from {derived_from!r} "
            "(re-parenting is not supported; restore 'parent:').",
        ))
    return out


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


def check_orphan_lineage(project: Project, analyses: list[str]) -> list[Problem]:
    if not project.lineage_dir.is_dir():
        return []
    return [
        Problem(project.rel(f), f"belongs to no analysis (config/{f.stem}.yaml does not exist).", "warning")
        for f in sorted(project.lineage_dir.glob("*.yaml"))
        if f.stem not in analyses
    ]


def check_orphan_scripts(project: Project, analyses: list[str]) -> list[Problem]:
    base = project.analysis_scripts_dir
    if not os.path.lexists(base):
        return []
    if base.is_symlink():
        return [Problem(project.rel(base), "is a symlink; workflow/analysis_scripts must be a real directory.")]
    if not base.is_dir():
        return []
    out: list[Problem] = []
    for d in sorted(base.iterdir()):
        if d.name.startswith("."):
            continue
        if d.name not in analyses:
            out.append(Problem(project.rel(d), f"belongs to no analysis (config/{d.name}.yaml does not exist).", "warning"))
            continue
        try:
            _managed, unmanaged = scripts.managed_files_of(project, d.name)
        except SnakemoltError as e:
            out.append(Problem(project.rel(d), str(e)))
            continue
        for u in unmanaged:
            out.append(Problem(project.rel(u), "is not listed in manifest.yaml (unmanaged file under analysis_scripts).", "warning"))
    return out


def check_ignored(project: Project, analyses: list[str]) -> list[Problem]:
    """Analysis files (and symlink targets) that Git ignores, or symlinks that are broken or leave the repo."""
    from . import gitutil

    files = [project.settings_file, project.defaults_file]
    for name in analyses:
        files += [project.analysis_file(name), project.rules_file(name), project.lineage_file(name)]
        try:
            managed, _unmanaged = scripts.managed_files_of(project, name)
            files += managed
        except SnakemoltError:
            mf = project.scripts_manifest(name)
            if os.path.lexists(mf):
                files.append(mf)
    present = [f for f in files if f.exists() or f.is_symlink()]
    out: list[Problem] = []
    if not gitutil.is_repo(project.root):
        for f in present:
            if f.is_symlink() and not f.exists():
                rel = project.rel(f)
                out.append(Problem(
                    rel,
                    f"is a broken symlink (points to {os.readlink(f)!r}, which does not exist).",
                ))
        return out
    try:
        for path, kind, detail in gitutil.link_problems(project.root, present):
            if kind == "broken":
                out.append(Problem(
                    path,
                    f"is a broken symlink (points to {detail!r}, which does not exist)."
                    if detail else "is a broken symlink.",
                ))
            elif kind == "loop":
                out.append(Problem(path, "is a symlink loop."))
            elif kind == "outside":
                out.append(Problem(
                    path,
                    f"is a symlink pointing outside the Git repository ({detail}), so a clone of the "
                    "project cannot read it.",
                ))
        hidden = gitutil.ignored(project.root, present, follow_links=True)
    except SnakemoltError as e:
        out.append(Problem("git", f"could not ask Git which files it ignores: {e}", "warning"))
        return out
    out += [Problem(path, f"is ignored by Git ({rule}), so no commit contains it: a clone of the "
                    "project runs differently. Change the ignore rule and commit the file.")
            for path, rule in hidden]
    return out


def check(project: Project) -> list[Problem]:
    out = check_settings(project)
    composed = None
    try:
        composed = schema.compose(project)
    except SnakemoltError as e:
        out.append(Problem("schema", str(e)))
    if composed is not None:
        out += check_defaults(project, composed)
    try:
        defaults = yamlio.load(project.defaults_file) if project.defaults_file.is_file() else {}
    except SnakemoltError:
        defaults = {}
    analyses = project.analyses()
    for name in analyses:
        out += check_analysis(project, name, composed, defaults)
    out += check_orphan_lineage(project, analyses)
    out += check_orphan_scripts(project, analyses)
    out += check_workdirs(project, analyses)
    out += check_ignored(project, analyses)
    return out


def errors(problems: list[Problem]) -> list[Problem]:
    return [p for p in problems if p.level == "error"]


__all__ = ["Problem", "check", "errors"]
