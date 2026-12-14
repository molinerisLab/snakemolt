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
from collections import OrderedDict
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


class _RuleRegistry(OrderedDict):
    """Snakemake's rule registry, in which a replaced rule's name finds the analysis's version.

    Lookups by name (``-R``, ``--until``, targets) follow the alias; iterating lists each rule once.
    """

    def __init__(self, rules, aliases: dict[str, str]):
        super().__init__(rules)
        self.aliases = aliases

    def __contains__(self, name) -> bool:
        return super().__contains__(name) or super().__contains__(self.aliases.get(name))

    def __missing__(self, name):
        if name in self.aliases and super().__contains__(self.aliases[name]):
            return self[self.aliases[name]]
        raise KeyError(name)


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
        """Retire replaced rule versions and register the run-record handlers. Call it last."""
        if self._finalized:
            return
        self._rebase_versions()
        self._retire_replaced()
        from .runs import RunRecorder

        RunRecorder(self).register()
        self._finalized = True

    def _retire_replaced(self) -> None:
        """Take every replaced version of an overridden rule out of this analysis's workflow.

        A ``ruleorder`` only says which producer Snakemake prefers: when the newest version
        cannot be used (an input it needs is missing), Snakemake quietly picks the next one,
        and ``input: rules.R.output`` names R as the producer outright. So the replaced rules
        are removed from the rules Snakemake schedules, and references to them are rebound:
        ``ruleorder`` and ``localrules`` entries name the newest version instead, inputs pinned
        to a replaced rule are pinned to the newest version (see ``_rebind_input``), and a
        replaced rule's name on the command line (``-R count_words``) means the newest version.
        ``rules.R`` in ``params:``, ``run:`` or input functions still gives R's own paths.
        """
        wf = self.workflow
        newest = {}
        for group in self.override_plan.ruleorder_groups():
            for name in group[1:]:
                newest[name] = group[0]
        if not newest:
            return
        try:
            registry, order, local = wf._rules, wf._ruleorder.order, wf._localrules
        except AttributeError as e:
            raise SnakemoltError(
                f"This Snakemake version does not expose {e.name!r}, which Snakemolt needs to apply "
                "rule overrides; use the Snakemake version the project pins."
            ) from None
        replaced = {name: registry[name] for name in newest if name in registry}
        for name in newest:
            registry.pop(name, None)
        wf._rules = _RuleRegistry(registry, newest)
        for rule in wf.rules:
            for item, dep in list(rule.dependencies.items()):
                if dep in newest:
                    _rebind_input(rule, item, replaced.get(dep), registry[newest[dep]])
        order[:] = [list(dict.fromkeys(newest.get(n, n) for n in clause)) for clause in order]
        for name in newest.keys() & local:
            local.discard(name)
            local.add(newest[name])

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


def _rebind_input(rule, item, old, new) -> None:
    """Pin ``rule``'s input ``item``, taken from ``rules.<old>.output``, to the override ``new``.

    If ``new`` still writes that path, only the pin changes. If it moved the output, the input
    follows it: to the output of the same name, else at the same position when ``new`` has as
    many outputs as ``old``. Anything else has no clear match and is refused.
    """
    if item is None or old is None or any(str(o) == str(item) for o in new.output):
        rule.dependencies[item] = new.name
        return
    index = next((i for i, o in enumerate(old.output) if str(o) == str(item)), None)
    name = next((n for n, (i, end) in old.output._names.items() if end is None and i == index), None)
    target = None
    if name is not None and name in new.output._names and new.output._names[name][1] is None:
        target = new.output[new.output._names[name][0]]
    elif index is not None and len(new.output) == len(old.output):
        target = new.output[index]
    if target is None:
        raise SnakemoltError(
            f"Rule '{rule.name}' takes {item} from rules.{old.name}.output, but override "
            f"'{new.name}' changes {old.name}'s outputs and no output of '{new.name}' clearly "
            f"stands for it. Give the output the same name in both rules (output: name=...), or "
            f"keep the number of outputs."
        )
    from snakemake.io import IOFile, AnnotatedString

    flagged = AnnotatedString(str(target))
    own = {k: v for k, v in getattr(item, "flags", {}).items() if k not in getattr(old.output[index], "flags", {})}
    flagged.flags.update({**getattr(target, "flags", {}), **own})
    moved = IOFile(flagged, rule=rule)
    del rule.dependencies[item]
    rule.dependencies[moved] = new.name
    for j, x in enumerate(rule.input):
        if str(x) == str(item):
            list.__setitem__(rule.input, j, moved)
    for n, (start, end) in list(rule.input._names.items()):
        rule.input._set_name(n, start, end)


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
