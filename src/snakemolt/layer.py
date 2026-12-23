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
from collections.abc import Iterator
from pathlib import Path
from typing import Callable

from . import __version__, gitutil, overrides, schema, yamlio
from .errors import SnakemoltError
from .naming import check_name
from .project import Project
from .resolve import Resolved, resolve

SKIP_VERSION_CHECK = "SNAKEMOLT_SKIP_VERSION_CHECK"


def _warn(message: str) -> None:
    try:
        from snakemake.logging import logger

        logger.warning(f"Snakemolt: {message}")
    except Exception:
        print(f"Snakemolt: {message}", file=sys.stderr)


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
    version_mismatches = [
        f"{package} {installed[package]} is installed but {project.rel(project.settings_file)} pins {pins[package]}"
        for package in ("snakemolt", "snakemake")
        if pins[package] and not _version_matches(installed[package], pins[package])
    ]
    if version_mismatches:
        raise SnakemoltError(
            "Version mismatch: "
            + "; ".join(version_mismatches)
            + ". Activate the project's environment (environment.yaml), or set "
            f"{SKIP_VERSION_CHECK}=1 for a run that is recorded as unchecked."
        )
    return {"installed": installed, "pins": pins, "checked": True}


def analysis_from_cwd(project: Project) -> str:
    cwd = Path.cwd().resolve()
    if cwd.parent != project.workdir(cwd.name).parent.resolve():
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

    def get(self, name, default=None):
        return self[name] if name in self else default


class _TrackedFlagList(list):
    """List returned by Snakemake's ``flag()`` on a ``Namedlist``, retaining its source collection.

    Slicing returns a plain ``list``, so bounded slices like ``ancient(rules.r.output.xs)[:2]``
    drop collection identity just like bare slices.
    """

    __slots__ = ("_snakemolt_source", "_snakemolt_flags", "_snakemolt_items")

    def __init__(self, items, source, flags: dict):
        super().__init__(items)
        self._snakemolt_source = source
        self._snakemolt_flags = flags
        self._snakemolt_items = tuple(self)

    def is_intact(self) -> bool:
        """Whether the list still holds the exact initial elements in their original order."""
        return len(self) == len(self._snakemolt_items) and all(a is b for a, b in zip(self, self._snakemolt_items))


def _freeze_iterators(value):
    """Materialize one-shot iterators in ``ruleinfo.input`` while preserving ``Namedlist`` identity."""
    if isinstance(value, Iterator):
        return [_freeze_iterators(item) for item in value]
    if isinstance(value, _TrackedFlagList):
        # Mutated collections are rebuilt element by element, including any new iterators.
        return value if value.is_intact() else [_freeze_iterators(item) for item in value]
    if type(value) is list:
        return [_freeze_iterators(item) for item in value]
    if type(value) is tuple:
        return tuple(_freeze_iterators(item) for item in value)
    return value


def _install_flag_tracker(workflow=None) -> None:
    """Wrap Snakemake's ``flag()`` idempotently so flagged ``Namedlist`` collections keep identity."""
    try:
        import snakemake.io as sio
        from snakemake.iocontainers import Namedlist
    except Exception:
        return
    original_flag = getattr(sio.flag, "_snakemolt_orig", None)
    if original_flag is None:
        original_flag = sio.flag

        def tracked_flag(value, flag_type, flag_value=True):
            flagged_value = original_flag(value, flag_type, flag_value=flag_value)
            if isinstance(value, _TrackedFlagList):
                if value.is_intact():
                    return _TrackedFlagList(
                        flagged_value,
                        value._snakemolt_source,
                        {**value._snakemolt_flags, flag_type: flag_value},
                    )
                return flagged_value
            if isinstance(value, Namedlist):
                return _TrackedFlagList(flagged_value, value, {flag_type: flag_value})
            return flagged_value

        tracked_flag._snakemolt_orig = original_flag
        sio.flag = tracked_flag
        for mod_name in ("snakemake.ioflags", "snakemake.io.flags.access_patterns"):
            try:
                module = __import__(mod_name, fromlist=["flag"])
                if getattr(module, "flag", None) is original_flag:
                    module.flag = tracked_flag
            except Exception:
                pass
    for namespace in (getattr(workflow, "globals", None), getattr(workflow, "vanilla_globals", None)):
        if isinstance(namespace, dict) and namespace.get("flag") is original_flag:
            namespace["flag"] = sio.flag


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
        self.script_bindings: dict = {}
        self.effective_scripts: dict = {}
        self._seen_proxies: dict[int, object] = {}
        self._pass_on_rule_settings()
        _install_flag_tracker(workflow)
        self._install_proxy_tracker()
        self._install_input_freezer()

    def _pass_on_rule_settings(self) -> None:
        """Apply the threads, resources and ancient inputs set for a rule to its overrides too.

        Snakemake looks up ``--set-threads``, ``--set-resources`` and ``--consider-ancient`` by name
        when it creates a rule, so this runs before any rule exists.
        """
        resource_settings = self.workflow.resource_settings
        self.override_plan.pass_on_settings(resource_settings._parsed_overwrite_threads)
        self.override_plan.pass_on_settings(
            resource_settings._parsed_overwrite_resources,
            merge=lambda inherited, own: type(own)({**inherited, **own}),
        )
        self.override_plan.pass_on_settings(self.workflow.workflow_settings.consider_ancient)

    def _pass_on_dag_settings(self) -> None:
        """Apply ``--groups`` and ``--batch`` of a rule to its overrides too."""
        workflow = self.workflow
        if workflow.group_settings is not None:
            self.override_plan.pass_on_settings(workflow.group_settings.overwrite_groups)
        batch = workflow.dag_settings.batch
        if batch is not None and workflow.is_rule(batch.rulename):
            batch.rulename = workflow.get_rule(batch.rulename).name

    def _after_loading(self, *actions: Callable[[], None]) -> None:
        """Run ``actions`` once the whole Snakefile is loaded, just before Snakemake prepares the DAG.

        Only then has Snakemake set the options of this execution, and has the project defined all
        its handlers, including those written after ``SM.finalize()``.
        """
        original_prepare_dag = self.workflow._prepare_dag

        def prepare_dag(*args, **kwargs):
            for action in actions:
                action()
            return original_prepare_dag(*args, **kwargs)

        self.workflow._prepare_dag = prepare_dag

    def _install_input_freezer(self) -> None:
        """Materialize one-shot iterators in ``ruleinfo.input`` before Snakemake consumes them."""
        workflow = self.workflow
        original_rule = getattr(workflow, "rule", None)
        if not callable(original_rule) or getattr(original_rule, "_snakemolt_wrapped", False):
            return

        def freeze_ruleinfo_input(target) -> None:
            input_spec = getattr(target, "input", None)
            if input_spec is None:
                return
            paths = getattr(input_spec, "paths", None)
            kwpaths = getattr(input_spec, "kwpaths", None)
            new_paths = (
                (
                    [_freeze_iterators(input_path) for input_path in paths]
                    if isinstance(paths, list)
                    else tuple(_freeze_iterators(input_path) for input_path in paths)
                )
                if paths is not None
                else paths
            )
            new_kwpaths = (
                {input_name: _freeze_iterators(input_value) for input_name, input_value in kwpaths.items()}
                if isinstance(kwpaths, dict)
                else kwpaths
            )
            if hasattr(input_spec, "_replace"):
                target.input = input_spec._replace(paths=new_paths, kwpaths=new_kwpaths)
            else:
                if paths is not None:
                    input_spec.paths = new_paths
                if isinstance(kwpaths, dict):
                    input_spec.kwpaths = new_kwpaths

        def wrapped_rule(*args, **kwargs):
            decorate = original_rule(*args, **kwargs)

            def wrapped_decorate(ruleinfo):
                freeze_ruleinfo_input(ruleinfo)
                freeze_ruleinfo_input(getattr(getattr(workflow, "modifier", None), "ruleinfo_overwrite", None))
                return decorate(ruleinfo)

            return wrapped_decorate

        wrapped_rule._snakemolt_wrapped = True
        workflow.rule = wrapped_rule

    def _install_proxy_tracker(self) -> None:
        """Retain overwritten ``RuleProxy`` objects when ``use rule`` copies a ``name:`` directive."""
        rules_namespace = (getattr(self.workflow, "globals", None) or {}).get("rules")
        original_register_rule = getattr(rules_namespace, "_register_rule", None)
        proxies = getattr(rules_namespace, "_rules", None)
        if not (callable(original_register_rule) and isinstance(proxies, dict)) or getattr(
            original_register_rule, "_snakemolt_wrapped", False
        ):
            return
        seen = self._seen_proxies

        def tracked_register(name, proxy):
            previous_proxy = proxies.get(name)
            if previous_proxy is not None and previous_proxy is not proxy:
                seen[id(previous_proxy)] = previous_proxy
            return original_register_rule(name, proxy)

        tracked_register._snakemolt_wrapped = True
        rules_namespace._register_rule = tracked_register

    def _snapshot_proxies(self) -> None:
        for namespace in _workflow_namespaces(self.workflow, {}):
            proxies = getattr(namespace.get("rules"), "_rules", None)
            if isinstance(proxies, dict):
                for proxy in proxies.values():
                    self._seen_proxies[id(proxy)] = proxy

    # --- helpers for the Snakefile ------------------------------------------------------
    def path(self, rel: str) -> str:
        """Absolute path of a file under workflow/, anchored on the real project location."""
        return str(self.project.workflow_dir / rel)

    def targets(self, project_targets: list | tuple = ()) -> list:
        extra = (self.config.get("snakemolt") or {}).get("targets") or []
        targets = list(project_targets)
        targets += [target for target in extra if target not in targets]
        return targets

    def override_files(self) -> list[str]:
        self._snapshot_proxies()
        return [str(f) for _, f in self.override_plan.files]

    # --- end of the Snakefile ----------------------------------------------------------
    def finalize(self) -> None:
        """Retire replaced rule versions, bind private scripts, and register run-record handlers."""
        if self._finalized:
            return
        self._rebase_versions()
        self._retire_replaced()
        from . import scripts

        self.script_bindings, self.effective_scripts = scripts.apply_to_workflow(self)
        self._guard_partial_metadata()
        from .runs import RunRecorder

        self._after_loading(self._pass_on_dag_settings, RunRecorder(self).register)
        self._finalized = True

    def _guard_partial_metadata(self) -> None:
        """Force any non-needrun job whose outputs only partially have Snakemake metadata.

        Snakemake skips params/code/input rerun checks whenever ``has_metadata(job)`` is False
        (any output of the active job lacks a metadata record), even when sibling outputs already
        exist with metadata. Wrapping ``dag.update_needrun`` before ``_build_dag`` ensures
        partial-metadata jobs are forced BEFORE Snakemake calculates priorities, groups, and
        scheduler readiness—both on initial DAG build and after checkpoint updates.
        """
        workflow = self.workflow
        original_build_dag = getattr(workflow, "_build_dag", None)
        if not callable(original_build_dag):
            return

        def wrap_dag(dag) -> None:
            if dag is None or getattr(dag, "_snakemolt_guarded", False):
                return
            original_update_needrun = getattr(dag, "update_needrun", None)
            if not callable(original_update_needrun):
                return
            warned: set[tuple[str, tuple[str, ...]]] = set()

            async def wrapped_update_needrun(create_inventory=False):
                await original_update_needrun(create_inventory=create_inventory)
                persistence = getattr(workflow, "persistence", None)
                if persistence is None:
                    return
                forced = []
                script_forced = []
                triggers = {
                    str(getattr(trigger, "name", trigger)).lower()
                    for trigger in (getattr(workflow, "rerun_triggers", None) or ())
                }
                check_scripts = bool(self.effective_scripts) and "code" in triggers
                claims_cache = None
                meta_cache = None
                workdir = Path.cwd()
                from . import runs as _runs

                for job in list(dag.jobs):
                    if dag.needrun(job) or not job.output or job in dag._finished:
                        continue
                    if dag.rules_allowed_for_needrun and job.rule.name not in dag.rules_allowed_for_needrun:
                        continue
                    has_meta = [
                        output_path
                        for output_path in job.output
                        if persistence.metadata(output_path) is not None
                    ]
                    missing_meta = [
                        output_path for output_path in job.output if persistence.metadata(output_path) is None
                    ]
                    if has_meta and missing_meta:
                        forced.append((job, missing_meta))
                        continue
                    # Also without any metadata (after --cleanup-metadata or --drop-metadata):
                    # Snakemake then compares only script mtimes, which a same-timestamp edit or a
                    # rebinding to an older file slips past.
                    if check_scripts:
                        root = self.override_plan.root_of(job.rule.name)
                        current_script = self.effective_scripts.get(root)
                        if current_script is None:
                            continue
                        if claims_cache is None:
                            claims_cache = {}
                            try:
                                for _record_file, run_record, writer, _inherited in _runs.latest_writers(workdir):
                                    claims_cache[writer["path"]] = (run_record, writer)
                            except SnakemoltError:
                                claims_cache = {}
                            meta_cache = dict(_runs.metadata_records(workdir))
                        is_managed = current_script.get("owner") != "shared"
                        rerun_reason = None
                        for output_path in job.output:
                            output_name = str(output_path)
                            claim = claims_cache.get(output_name)
                            if claim is None:
                                if is_managed:
                                    rerun_reason = "no run record with script identity for private script binding"
                                    break
                                continue
                            run_record, writer = claim
                            meta = meta_cache.get(output_name)
                            prob = _runs.writer_problem(workdir / output_name, writer, meta)
                            # The claim still names the output's script when Snakemake's metadata is
                            # gone but the output is the recorded one, or after --touch ("unknown").
                            usable = (
                                prob is None
                                or writer.get("state") == "unknown"
                                or (
                                    meta is None
                                    and writer.get("state") == "recorded"
                                    and writer.get("output_stamp")
                                    and _runs.output_stamp(workdir / output_name) == writer["output_stamp"]
                                )
                            )
                            if not usable:
                                if is_managed:
                                    rerun_reason = f"unconfirmed writer ({prob}) for private script binding"
                                    break
                                continue
                            previous_script = writer.get("script") if isinstance(writer.get("script"), dict) else None
                            if previous_script is None and isinstance(run_record.get("scripts"), dict):
                                previous_script = run_record["scripts"].get(root)
                            if isinstance(previous_script, dict) and previous_script.get("sha256"):
                                if previous_script["sha256"] != current_script.get("sha256"):
                                    rerun_reason = (
                                        f"script content changed ({previous_script.get('path')} -> "
                                        f"{current_script.get('path')})"
                                    )
                                    break
                            elif is_managed:
                                rerun_reason = "no recorded script identity for private script binding"
                                break
                        if rerun_reason is not None:
                            script_forced.append((job, rerun_reason))
                if not forced and not script_forced:
                    return
                for job, missing_meta in forced:
                    dag.forcefiles.update(job.output)
                    key = (job.rule.name, tuple(str(output_path) for output_path in missing_meta))
                    if key not in warned:
                        warned.add(key)
                        shown = ", ".join(str(output_path) for output_path in missing_meta[:3]) + (
                            ", ..." if len(missing_meta) > 3 else ""
                        )
                        _warn(
                            f"forcing rule '{job.rule.name}' because its outputs have partial metadata "
                            f"(missing metadata for {shown}); downstream jobs will also rerun."
                        )
                for job, rerun_reason in script_forced:
                    dag.forcefiles.update(job.output)
                    key = ("script", job.rule.name, rerun_reason)
                    if key not in warned:
                        warned.add(key)
                        _warn(
                            f"forcing rule '{job.rule.name}' because {rerun_reason}; downstream jobs will also rerun."
                        )
                await original_update_needrun(create_inventory=False)

            dag.update_needrun = wrapped_update_needrun
            dag._snakemolt_guarded = True

        def wrapped_build_dag():
            dag = getattr(workflow, "dag", None) or getattr(workflow, "_dag", None)
            wrap_dag(dag)
            original_build_dag()

        workflow._build_dag = wrapped_build_dag

    def _retire_replaced(self) -> None:
        """Take every replaced version of an overridden rule out of this analysis's workflow.

        A ``ruleorder`` only says which producer Snakemake prefers: when the newest version
        cannot be used (an input it needs is missing), Snakemake quietly picks the next one,
        and ``input: rules.R.output`` names R as the producer outright. So the replaced rules
        are removed from the rules Snakemake schedules, and references to them are rebound:
        ``ruleorder`` and ``localrules`` entries name the newest version instead, inputs pinned
        to a replaced rule are pinned to the newest version (see ``_rebind_rule``), ``rules.R``
        and ``checkpoints.R`` proxies point to the newest version, and a replaced rule's name on
        the command line (``-R count_words``) means the newest version.
        """
        workflow = self.workflow
        groups = self.override_plan.ruleorder_groups()
        if not groups:
            return
        try:
            registry, order, local = workflow._rules, workflow._ruleorder.order, workflow._localrules
        except AttributeError as e:
            raise SnakemoltError(
                f"This Snakemake version does not expose {e.name!r}, which Snakemolt needs to apply "
                "rule overrides; use the Snakemake version the project pins."
            ) from None
        # Only retire rules whose override was actually registered (a conditional override whose
        # branch did not run leaves the earlier version active).
        newest: dict[str, str] = {}
        for group in groups:
            active = [name for name in group if name in registry]
            if len(active) < 2:
                continue
            for name in active[1:]:
                newest[name] = active[0]
        if not newest:
            return
        replaced = {name: registry[name] for name in newest}
        collection_refs = _collect_proxy_refs(
            workflow, replaced, registry, newest, extra_proxies=self._seen_proxies.values()
        )
        for name in newest:
            registry.pop(name, None)
        workflow._rules = _RuleRegistry(registry, newest)
        if getattr(workflow, "default_target", None) in newest:
            workflow.default_target = newest[workflow.default_target]
        for rule in workflow.rules:
            _rebind_rule(rule, replaced, registry, newest, collection_refs)
        for old_name, old_rule in replaced.items():
            if getattr(old_rule, "is_checkpoint", False):
                registry[newest[old_name]].is_checkpoint = True
        _rebind_proxies(workflow, replaced, registry, newest)
        order[:] = [
            list(dict.fromkeys(newest.get(rule_name, rule_name) for rule_name in clause)) for clause in order
        ]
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
            for version in versions:
                try:
                    self.workflow.get_rule(version.name).basedir = basedir
                except Exception:
                    continue


def _output_slot(outputs, index: int) -> tuple[str | None, int, int]:
    """Return ``(name, offset, length)`` for output position ``index`` in Namedlist ``outputs``."""
    for name, (start, end) in outputs._names.items():
        if end is None and start == index:
            return name, 0, 1
        if end is not None and start <= index < end:
            return name, index - start, end - start
    return None, 0, 1


def _named_slice(outputs, name: str) -> tuple[int, int] | None:
    if name not in outputs._names:
        return None
    start, end = outputs._names[name]
    return (start, start + 1) if end is None else (start, end)


def _match_moved_output(item, old_outputs, new_outputs):
    """Map an input ``item`` from ``old_outputs`` to the corresponding output in ``new_outputs``.

    Named outputs match by name first (including multi-file named slices of unchanged length),
    so swapping or shifting output paths between named outputs follows the name rather than
    colliding on the old path. A named multi-file output whose length changed returns
    ``("length_changed", name, old_length, new_length)`` unless rebound as a whole named collection
    in ``_rebind_rule``. Unnamed outputs match by exact path, then by position when the
    output count is unchanged. Returns ``("ok", old_item, target)`` or an error tuple/None.
    """
    index = next((old_index for old_index, output in enumerate(old_outputs) if str(output) == str(item)), None)
    if index is None:
        if any(str(output) == str(item) for output in new_outputs):
            return ("ok", None, item)
        return None
    name, offset, old_length = _output_slot(old_outputs, index)
    if name is not None:
        output_slice = _named_slice(new_outputs, name)
        if output_slice is not None:
            slice_start, slice_end = output_slice
            new_length = slice_end - slice_start
            if new_length == old_length:
                return ("ok", old_outputs[index], new_outputs[slice_start + offset])
            return ("length_changed", name, old_length, new_length)
        # Name dropped in the override: only match an unnamed output, never a differently named one.
        for new_index, output in enumerate(new_outputs):
            if str(output) == str(item) and _output_slot(new_outputs, new_index)[0] is None:
                return ("ok", old_outputs[index], output)
        if len(new_outputs) == len(old_outputs) and _output_slot(new_outputs, index)[0] is None:
            return ("ok", old_outputs[index], new_outputs[index])
        return None
    for new_index, output in enumerate(new_outputs):
        if str(output) == str(item) and _output_slot(new_outputs, new_index)[0] is None:
            return ("ok", old_outputs[index], output)
    if len(new_outputs) == len(old_outputs) and _output_slot(new_outputs, index)[0] is None:
        return ("ok", old_outputs[index], new_outputs[index])
    for output in new_outputs:
        if str(output) == str(item):
            return ("ok", old_outputs[index], output)
    if len(new_outputs) == len(old_outputs):
        return ("ok", old_outputs[index], new_outputs[index])
    return None


def _modifies_prefixes(path_modifier) -> bool:
    """Whether a Snakemake ``PathModifier`` (or any inner modifier) rewrites path prefixes."""
    while path_modifier is not None:
        if getattr(path_modifier, "prefix", None) or getattr(path_modifier, "_prefix_replacements", None):
            return True
        path_modifier = getattr(path_modifier, "inner_modifier", None)
    return False


def _clone_iofile(target, owner_rule, extra_flags: dict | None = None, *, skip_prefix: bool = False):
    from snakemake.io import AnnotatedString, IOFile
    from snakemake.path_modifier import PATH_MODIFIER_FLAG

    flagged = AnnotatedString(str(target))
    flagged.flags.update(getattr(target, "flags", {}))
    if extra_flags:
        flagged.flags.update(extra_flags)
    if skip_prefix:
        flagged.flags[PATH_MODIFIER_FLAG] = True
    cloned = IOFile(flagged, rule=owner_rule)
    if getattr(target, "storage_object", None) is not None:
        cloned.clone_storage_object(target)
    return cloned


def _make_moved_iofile(rule, item, old_item, target, *, skip_prefix: bool = False):
    old_flags = getattr(old_item, "flags", {}) if old_item is not None else {}
    own_flags = {k: v for k, v in getattr(item, "flags", {}).items() if k not in old_flags}
    return _clone_iofile(target, rule, extra_flags=own_flags, skip_prefix=skip_prefix)


def _workflow_namespaces(workflow, replaced: dict) -> list[dict]:
    namespaces = []
    seen: set[int] = set()
    for namespace in (
        getattr(workflow, "globals", None),
        *(
            getattr(rule, "module_globals", None)
            for rule in (*(getattr(workflow, "rules", ()) or ()), *replaced.values())
        ),
    ):
        if isinstance(namespace, dict) and id(namespace) not in seen:
            seen.add(id(namespace))
            namespaces.append(namespace)
    return namespaces


def _collect_proxy_refs(workflow, replaced: dict, registry: dict, newest: dict[str, str],
                        extra_proxies=()) -> dict[int, tuple]:
    """Collect exact ``Namedlist`` objects produced by ``rules.<old>.output`` and its named slices.

    Because ``RuleProxy.output`` is a ``@lazy_property``, any static reference to
    ``rules.<old>.output`` or ``rules.<old>.output.<name>`` retains that exact ``Namedlist``
    instance in ``rule.ruleinfo.input``—even when the collection is originally empty—whereas a
    bounded slice like ``rules.<old>.output.pieces[:2]`` or an explicit list produces a plain
    ``list`` with a different identity.
    """
    refs: dict[int, tuple] = {}
    all_proxies = list(extra_proxies)
    for namespace in _workflow_namespaces(workflow, replaced):
        proxies = getattr(namespace.get("rules"), "_rules", None)
        if isinstance(proxies, dict):
            all_proxies.extend(proxies.values())
    for proxy in all_proxies:
        old_rule = getattr(proxy, "rule", None)
        rule_name = getattr(old_rule, "name", None)
        if rule_name not in newest:
            continue
        old_outputs = proxy.__dict__.get("_output")
        if old_outputs is None:
            old_outputs = proxy.__dict__.get("output")
        if old_outputs is None:
            continue
        new_rule = registry[newest[rule_name]]
        refs[id(old_outputs)] = (old_rule, new_rule, None, old_outputs)
        for attr_name, (_start, end) in old_outputs._names.items():
            if end is not None:
                named_outputs = getattr(old_outputs, attr_name, None)
                if named_outputs is not None:
                    refs[id(named_outputs)] = (old_rule, new_rule, attr_name, old_outputs)
    return refs


def _rebind_rule(rule, replaced: dict, registry: dict, newest: dict[str, str],
                 collection_refs: dict[int, tuple]) -> None:
    """Rebind direct ``rules.<old>.output`` inputs and parameters of ``rule`` to the active override in one pass.

    Uses ``rule.ruleinfo.input`` (Snakemake's unflattened input expressions) so whole named
    collection references (``rules.<old>.output.<name>``, even when originally empty) are
    distinguished by object identity from bounded slices (``pieces[:2]``), explicit lists, and
    whole-rule output references (``rules.<old>.output``).
    """
    from snakemake.io import _IOFile
    from snakemake.rules import RuleProxy

    proxy_cache: dict[str, object] = {}

    def outputs_of(output_rule):
        if output_rule.name not in proxy_cache:
            proxy_cache[output_rule.name] = RuleProxy(output_rule).output
        return proxy_cache[output_rule.name]

    skip_prefix = _modifies_prefixes(getattr(rule, "input_modifier", None))

    def rewrite(value, *, param=False):
        extra_flags: dict | None = None
        source = value
        if isinstance(value, _TrackedFlagList) and value.is_intact() and id(value._snakemolt_source) in collection_refs:
            source = value._snakemolt_source
            extra_flags = value._snakemolt_flags
        if id(source) in collection_refs:
            old_rule, new_rule, attr_name, old_outputs = collection_refs[id(source)]
            new_outputs = outputs_of(new_rule)
            if param and extra_flags is None and (attr_name is None or attr_name in new_outputs._names):
                # Preserve the named collection for attribute access in params.
                return (new_outputs if attr_name is None else getattr(new_outputs, attr_name)), True
            if attr_name is None:
                if len(new_outputs) != len(old_outputs):
                    what = (f"{old_outputs[0]} from rules.{old_rule.name}.output"
                            if len(old_outputs) == 1 else f"rules.{old_rule.name}.output")
                    raise SnakemoltError(
                        f"Rule '{rule.name}' takes {what}, but override '{new_rule.name}' "
                        f"changes {old_rule.name}'s outputs from {len(old_outputs)} to {len(new_outputs)}. "
                        f"Use an input function (lambda wc: rules.{old_rule.name}.output) to "
                        f"follow a changing output set, or select specific named outputs "
                        f"(rules.{old_rule.name}.output.<name>)."
                    )
                return [
                    _clone_iofile(output, new_rule, extra_flags, skip_prefix=skip_prefix)
                    for output in new_outputs
                ], True
            output_slice = _named_slice(new_outputs, attr_name)
            if output_slice is None:
                raise SnakemoltError(
                    f"Rule '{rule.name}' takes rules.{old_rule.name}.output.{attr_name}, "
                    f"but override '{new_rule.name}' no longer defines output '{attr_name}'."
                )
            slice_start, slice_end = output_slice
            return [
                _clone_iofile(output, new_rule, extra_flags, skip_prefix=skip_prefix)
                for output in new_outputs[slice_start:slice_end]
            ], True

        if isinstance(value, _IOFile) and getattr(value, "rule", None) is not None and value.rule.name in newest:
            old_rule = value.rule
            old_outputs = outputs_of(old_rule)
            if not (any(str(value) == str(output) for output in old_outputs) or value in old_rule.output):
                return value, False
            new_rule = registry[newest[old_rule.name]]
            match = _match_moved_output(value, old_outputs, outputs_of(new_rule))
            if match is None:
                raise SnakemoltError(
                    f"Rule '{rule.name}' takes {value} from rules.{old_rule.name}.output, but "
                    f"override '{new_rule.name}' changes {old_rule.name}'s outputs and no "
                    f"output of '{new_rule.name}' clearly stands for it. Give the output the "
                    f"same name in both rules (output: name=...), or keep the number of outputs."
                )
            if match[0] == "length_changed":
                _, output_name, old_length, new_length = match
                raise SnakemoltError(
                    f"Rule '{rule.name}' takes {value} from rules.{old_rule.name}.output.{output_name}, "
                    f"but override '{new_rule.name}' changed its length from {old_length} to {new_length}. "
                    f"Static slices or element selections cannot safely follow a resized output "
                    f"list: use an input function (e.g. lambda wc: rules.{old_rule.name}.output."
                    f"{output_name}[:2] or lambda wc: rules.{old_rule.name}.output.{output_name})."
                )
            _, old_item, target = match
            if param:
                return target, True
            return _make_moved_iofile(new_rule, value, old_item, target, skip_prefix=skip_prefix), True

        if param and type(value) is dict:
            mapped = {key: rewrite(original_value, param=True) for key, original_value in value.items()}
            if any(changed for _, changed in mapped.values()):
                return {key: original_value for key, (original_value, _) in mapped.items()}, True
        if isinstance(value, (list, tuple)):
            changed = False
            items = []
            for item_value in value:
                rewritten_item, item_changed = rewrite(item_value, param=param)
                changed |= item_changed
                items.append(rewritten_item)
            if changed:
                return (tuple(items) if isinstance(value, tuple) else items), True
        return value, False

    # Static params are evaluated before overrides load. Update the positional
    # entries and named attributes together, even for rules without inputs.
    params = rule.params
    for i, value in enumerate(params):
        updated, changed = rewrite(value, param=True)
        if changed:
            params[i] = updated
    for name, (start, end) in params._names.items():
        params._set_name(name, start, end)

    input_spec = getattr(getattr(rule, "ruleinfo", None), "input", None)
    if input_spec is not None:
        any_changed = False
        new_paths = []
        for input_path in input_spec.paths:
            rewritten_path, item_changed = rewrite(input_path)
            any_changed |= item_changed
            new_paths.append(rewritten_path)
        new_kwpaths = {}
        for key, original_value in input_spec.kwpaths.items():
            rewritten_value, item_changed = rewrite(original_value)
            any_changed |= item_changed
            new_kwpaths[key] = rewritten_value

        has_unnamed_dependency = None in rule.dependencies and rule.dependencies[None] in newest
        if (
            not any_changed
            and not has_unnamed_dependency
            and not any(dependency in newest for dependency in rule.dependencies.values())
        ):
            return
        if any_changed:
            unnamed_dependency = newest.get(rule.dependencies[None], rule.dependencies[None]) if None in rule.dependencies else None
            rule._input = type(rule.input)()
            rule.dependencies.clear()
            rule.set_input(*new_paths, **new_kwpaths)
            if unnamed_dependency is not None:
                rule.dependencies[None] = unnamed_dependency
            return
        if has_unnamed_dependency:
            rule.dependencies[None] = newest[rule.dependencies[None]]
            return

    # Fallback when ruleinfo.input is unavailable
    to_delete = []
    to_add = {}
    replacements: dict[str, object] = {}
    for item, dependency_rule in list(rule.dependencies.items()):
        if dependency_rule not in newest:
            continue
        new = registry[newest[dependency_rule]]
        old = replaced.get(dependency_rule)
        if item is None or old is None:
            to_add[item] = new.name
            continue
        match = _match_moved_output(item, outputs_of(old), outputs_of(new))
        if match is None:
            raise SnakemoltError(
                f"Rule '{rule.name}' takes {item} from rules.{old.name}.output, but override "
                f"'{new.name}' changes {old.name}'s outputs and no output of '{new.name}' clearly "
                f"stands for it. Give the output the same name in both rules (output: name=...), or "
                f"keep the number of outputs."
            )
        if match[0] == "length_changed":
            _, output_name, old_length, new_length = match
            raise SnakemoltError(
                f"Rule '{rule.name}' takes {item} from rules.{old.name}.output.{output_name}, but override "
                f"'{new.name}' changed its length from {old_length} to {new_length}. Use an input function "
                f"(lambda wc: rules.{old.name}.output.{output_name})."
            )
        _, old_item, target = match
        if str(target) == str(item):
            to_add[item] = new.name
            continue
        moved = _make_moved_iofile(rule, item, old_item, target)
        to_delete.append(item)
        to_add[moved] = new.name
        replacements[str(item)] = moved
    for item in to_delete:
        rule.dependencies.pop(item, None)
    rule.dependencies.update(to_add)
    if replacements:
        for j, x in enumerate(rule.input):
            if not callable(x) and str(x) in replacements:
                list.__setitem__(rule.input, j, replacements[str(x)])
        for n, (start, end) in list(rule.input._names.items()):
            rule.input._set_name(n, start, end)


def _rebind_proxies(workflow, replaced: dict, registry: dict, newest: dict[str, str]) -> None:
    """Point ``rules.<old>`` and ``checkpoints.<old>`` proxies to the active override."""
    for namespace in _workflow_namespaces(workflow, replaced):
        rules_namespace = namespace.get("rules")
        proxies = getattr(rules_namespace, "_rules", None)
        if isinstance(proxies, dict):
            for key, proxy in list(proxies.items()):
                rule_name = getattr(getattr(proxy, "rule", None), "name", None)
                if rule_name in newest:
                    proxies[key] = type(proxy)(registry[newest[rule_name]])
        checkpoints_namespace = namespace.get("checkpoints")
        if checkpoints_namespace is not None and hasattr(checkpoints_namespace, "__dict__"):
            for attribute_name, checkpoint_proxy in list(vars(checkpoints_namespace).items()):
                rule_name = getattr(getattr(checkpoint_proxy, "rule", None), "name", None)
                if rule_name in newest and hasattr(checkpoint_proxy, "checkpoints"):
                    target = registry[newest[rule_name]]
                    target.is_checkpoint = True
                    setattr(
                        checkpoints_namespace,
                        attribute_name,
                        type(checkpoint_proxy)(target, checkpoint_proxy.checkpoints),
                    )
                    if not hasattr(checkpoints_namespace, target.name):
                        setattr(
                            checkpoints_namespace,
                            target.name,
                            type(checkpoint_proxy)(target, checkpoint_proxy.checkpoints),
                        )
                    for old_name, new_name in newest.items():
                        if new_name == target.name and not hasattr(checkpoints_namespace, old_name):
                            setattr(
                                checkpoints_namespace,
                                old_name,
                                type(checkpoint_proxy)(target, checkpoint_proxy.checkpoints),
                            )


def _shared_envs(workflow, project: Project) -> None:
    """Keep the standard Conda prefix stable and serialize only environment setup."""
    import fcntl
    from functools import wraps

    settings = getattr(workflow, "deployment_settings", None)
    prefix = getattr(settings, "conda_prefix", None)
    if not prefix or Path(prefix).resolve() != (project.state_dir / "envs").resolve():
        return  # respect a custom profile or --conda-prefix
    from snakemake.settings.types import DeploymentMethod

    if DeploymentMethod.CONDA not in settings.deployment_method:
        return
    # Conda may embed the installation path in scripts. A linked checkout can
    # disappear while the environment is still used from the main checkout.
    prefix = Path(prefix).resolve()
    settings.conda_prefix = prefix

    # Snakemake 9.27 builds the DAG after reading the Snakefile. Its normal
    # locks are per workdir, so two creators can delete each other's partial
    # environments. Wrap only this workflow's DAG, including checkpoint updates.
    prepare = workflow._prepare_dag

    @wraps(prepare)
    def prepare_dag(*args, **kwargs):
        result = prepare(*args, **kwargs)
        dag = workflow.dag
        create = dag.create_conda_envs

        @wraps(create)
        def create_envs(*a, **kw):
            if workflow.dryrun or not dag.conda_envs:
                return create(*a, **kw)
            with (prefix.parent / "envs.lock").open("a") as lock:
                fcntl.flock(lock, fcntl.LOCK_EX)
                return create(*a, **kw)

        dag.create_conda_envs = create_envs
        return result

    workflow._prepare_dag = prepare_dag


def setup(workflow, config: dict, *, input_manifest: Callable | None = None,
          preflight: Callable | None = None) -> Context:
    from snakemake.settings.enums import PersistenceBackend

    main = Path(workflow.main_snakefile).resolve()
    project = Project(main.parent.parent)
    if not project.settings_file.is_file():
        raise SnakemoltError(
            f"{main} is not a Snakemolt project Snakefile (no {project.settings_file})."
        )
    gitutil.require_usable_checkout(project.root)
    versions = check_versions(project)
    name = analysis_from_cwd(project)
    _shared_envs(workflow, project)

    config_settings = getattr(workflow, "config_settings", None)
    if getattr(config_settings, "replace_workflow_config", False):
        raise SnakemoltError(
            "--replace-workflow-config is not supported: it would discard the analysis's resolved "
            "configuration. Use --config / --configfile to override single values."
        )
    if workflow.workflow_settings.persistence_backend != PersistenceBackend.FILE:
        raise SnakemoltError(
            "--persistence-backend db is not supported: Snakemolt needs Snakemake's lock and metadata files "
            "to protect running analyses, record runs and reuse results. Remove the option, also from your profile."
        )
    cli = copy.deepcopy(dict(getattr(config_settings, "overwrite_config", None) or {}))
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
