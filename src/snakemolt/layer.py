"""The workflow layer, loaded by the project's ``workflow/Snakefile``.

It works the same under plain ``snakemake`` (run inside ``results/<A>``, or from the project root
with ``--snakefile workflow/Snakefile --directory results/<A>``) and under ``snakemolt run``.

    import snakemolt
    SM = snakemolt.setup(workflow, config)
    rule all:
        input: SM.targets([...])
    module m:
        snakefile: SM.path("modules/m/workflow/Snakefile")
        config: config
    use rule * from m as m_*
    for _f in SM.override_files():
        include: _f
    SM.finalize()
"""

from __future__ import annotations

import copy
import os
import sys
from pathlib import Path
from typing import Callable

from . import __version__, overrides, schema, yamlio
from .errors import SnakemoltError
from .naming import check_name
from .project import Project
from .resolve import Resolved, resolve

SKIP_VERSION_CHECK = "SNAKEMOLT_SKIP_VERSION_CHECK"


def _warn(msg: str) -> None:
    try:
        from snakemake.logging import logger

        logger.warning(f"Snakemolt: {msg}")
    except Exception:
        print(f"Snakemolt: {msg}", file=sys.stderr)


def _version_matches(installed: str, wanted: str) -> bool:
    from packaging.specifiers import SpecifierSet
    from packaging.version import Version

    wanted = wanted.strip()
    if wanted and wanted[0] in "<>=!~":
        return Version(installed) in SpecifierSet(wanted)
    return Version(installed) == Version(wanted)


def check_versions(project: Project) -> dict:
    """Compare installed Snakemolt and Snakemake with the project's pins."""
    import snakemake

    settings = project.settings()
    pins = {
        "snakemolt": (settings.get("snakemolt") or {}).get("version"),
        "snakemake": (settings.get("snakemake") or {}).get("version"),
    }
    installed = {"snakemolt": __version__, "snakemake": snakemake.__version__}
    if os.environ.get(SKIP_VERSION_CHECK) == "1":
        return {"installed": installed, "pins": pins, "checked": False}
    bad = [
        f"{k} {installed[k]} is installed but {project.rel(project.settings_file)} pins {pins[k]}"
        for k in ("snakemolt", "snakemake")
        if pins[k] and not _version_matches(installed[k], pins[k])
    ]
    if bad:
        raise SnakemoltError(
            "Version mismatch: "
            + "; ".join(bad)
            + ". Activate the project's environment (environment.yaml), or set "
            f"{SKIP_VERSION_CHECK}=1 for a run that is recorded as unchecked."
        )
    return {"installed": installed, "pins": pins, "checked": True}


def analysis_from_cwd(project: Project) -> str:
    cwd = Path.cwd().resolve()
    results = project.results_dir.resolve()
    if cwd.parent != results:
        raise SnakemoltError(
            f"Snakemake is running in {cwd}, which is not an analysis working directory. "
            f"Run it inside {project.rel(project.results_dir)}/<analysis>, or from the project root "
            "with --snakefile workflow/Snakefile --directory results/<analysis> "
            "(or use 'snakemolt run <analysis>')."
        )
    name = check_name(cwd.name, "working-directory name")
    if not project.exists(name):
        raise SnakemoltError(
            f"Working directory results/{name} has no configuration file config/{name}.yaml."
        )
    link = cwd / "config.yaml"
    if link.exists() or link.is_symlink():
        target = link.resolve()
        if target != project.analysis_file(name).resolve():
            raise SnakemoltError(
                f"results/{name}/config.yaml points to {target}, not to config/{name}.yaml. "
                "The working-directory name, the config file and the rule suffix must match."
            )
    return name


class Context:
    """What ``snakemolt.setup()`` returns to the Snakefile (conventionally named ``SM``)."""

    def __init__(self, workflow, config: dict, project: Project, name: str, resolved: Resolved,
                 versions: dict, input_manifest: Callable | None):
        self.workflow = workflow
        self.config = config
        self.project = project
        self.name = name
        self.resolved = resolved
        self.versions = versions
        self.input_manifest = input_manifest
        self.override_plan = overrides.plan(project, resolved)
        overrides.require_clean(self.override_plan)
        self._finalized = False

    # --- helpers for the Snakefile ------------------------------------------------------
    def path(self, rel: str) -> str:
        """Absolute path of a file under workflow/, anchored on the real project location."""
        return str(self.project.workflow_dir / rel)

    def targets(self, project_targets: list | tuple = ()) -> list:
        extra = (self.config.get("snakemolt") or {}).get("targets") or []
        out = list(project_targets)
        out += [t for t in extra if t not in out]
        return out

    def override_files(self) -> list[str]:
        return [str(f) for _, f in self.override_plan.files]

    # --- end of the Snakefile ----------------------------------------------------------
    def finalize(self) -> None:
        """Order rule versions and register the run-record handlers. Call it last."""
        if self._finalized:
            return
        self._rebase_versions()
        for group in self.override_plan.ruleorder_groups():
            self.workflow.ruleorder(*group)
        from .runs import RunRecorder

        RunRecorder(self).register()
        self._finalized = True


    def _rebase_versions(self) -> None:
        """Resolve relative paths of every override version against the overridden rule.

        A local ``use rule X as Y`` gives Y the directory of the file it is written in,
        so a module rule's ``script:`` would be looked up in workflow/rules/. Snakemolt
        keeps the directory of the shared rule instead; files of your own are given
        with ``SM.path(...)``.
        """
        for root, versions in self.override_plan.versions.items():
            try:
                basedir = self.workflow.get_rule(root).basedir
            except Exception:
                continue
            for v in versions:
                try:
                    self.workflow.get_rule(v.name).basedir = basedir
                except Exception:
                    continue


def setup(workflow, config: dict, *, input_manifest: Callable | None = None,
          preflight: Callable | None = None) -> Context:
    main = Path(workflow.main_snakefile).resolve()
    project = Project(main.parent.parent)
    if not project.settings_file.is_file():
        raise SnakemoltError(
            f"{main} is not a Snakemolt project Snakefile (no {project.settings_file})."
        )
    versions = check_versions(project)
    name = analysis_from_cwd(project)

    cs = getattr(workflow, "config_settings", None)
    if getattr(cs, "replace_workflow_config", False):
        raise SnakemoltError(
            "--replace-workflow-config is not supported: it would discard the analysis's resolved "
            "configuration. Use --config / --configfile to override single values."
        )
    cli = copy.deepcopy(dict(getattr(cs, "overwrite_config", None) or {}))
    resolved = resolve(project, name, cli=cli)

    config.clear()
    config.update(copy.deepcopy(resolved.config))

    defaults = yamlio.load(project.defaults_file) if project.defaults_file.is_file() else {}
    schema.validate(config, schema.compose(project), defaults=defaults, what=name)
    if cli:
        _warn(f"--config/--configfile overrides are applied last; this run is recorded as divergent: {cli}")
    if preflight is not None:
        preflight(config)
    return Context(workflow, config, project, name, resolved, versions, input_manifest)
