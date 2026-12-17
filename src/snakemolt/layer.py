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


def _freeze_iterators(val):
    """Materialize one-shot iterators in ``ruleinfo.input`` while preserving ``Namedlist`` identity."""
    if isinstance(val, Iterator):
        return [_freeze_iterators(x) for x in val]
    if isinstance(val, _TrackedFlagList):
        # Mutated collections are rebuilt element by element, including any new iterators.
        return val if val.is_intact() else [_freeze_iterators(x) for x in val]
    if type(val) is list:
        return [_freeze_iterators(x) for x in val]
    if type(val) is tuple:
        return tuple(_freeze_iterators(x) for x in val)
    return val


def _install_flag_tracker(workflow=None) -> None:
    """Wrap Snakemake's ``flag()`` idempotently so flagged ``Namedlist`` collections keep identity."""
    try:
        import snakemake.io as sio
        from snakemake.iocontainers import Namedlist
    except Exception:
        return
    orig_flag = getattr(sio.flag, "_snakemolt_orig", None)
    if orig_flag is None:
        orig_flag = sio.flag

        def tracked_flag(value, flag_type, flag_value=True):
            res = orig_flag(value, flag_type, flag_value=flag_value)
            if isinstance(value, _TrackedFlagList):
                if value.is_intact():
                    return _TrackedFlagList(res, value._snakemolt_source, {**value._snakemolt_flags, flag_type: flag_value})
                return res
            if isinstance(value, Namedlist):
                return _TrackedFlagList(res, value, {flag_type: flag_value})
            return res

        tracked_flag._snakemolt_orig = orig_flag
        sio.flag = tracked_flag
        for mod_name in ("snakemake.ioflags", "snakemake.io.flags.access_patterns"):
            try:
                mod = __import__(mod_name, fromlist=["flag"])
                if getattr(mod, "flag", None) is orig_flag:
                    mod.flag = tracked_flag
            except Exception:
                pass
    for ns in (getattr(workflow, "globals", None), getattr(workflow, "vanilla_globals", None)):
        if isinstance(ns, dict) and ns.get("flag") is orig_flag:
            ns["flag"] = sio.flag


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
        _install_flag_tracker(workflow)
        self._install_proxy_tracker()
        self._install_input_freezer()

    def _install_input_freezer(self) -> None:
        """Materialize one-shot iterators in ``ruleinfo.input`` before Snakemake consumes them."""
        wf = self.workflow
        orig_rule = getattr(wf, "rule", None)
        if not callable(orig_rule) or getattr(orig_rule, "_snakemolt_wrapped", False):
            return

        def freeze_ri(target) -> None:
            ri = getattr(target, "input", None)
            if ri is None:
                return
            paths = getattr(ri, "paths", None)
            kwpaths = getattr(ri, "kwpaths", None)
            new_paths = ([_freeze_iterators(p) for p in paths] if isinstance(paths, list)
                         else tuple(_freeze_iterators(p) for p in paths)) if paths is not None else paths
            new_kw = {k: _freeze_iterators(v) for k, v in kwpaths.items()} if isinstance(kwpaths, dict) else kwpaths
            if hasattr(ri, "_replace"):
                target.input = ri._replace(paths=new_paths, kwpaths=new_kw)
            else:
                if paths is not None:
                    ri.paths = new_paths
                if isinstance(kwpaths, dict):
                    ri.kwpaths = new_kw

        def wrapped_rule(*args, **kwargs):
            decorate = orig_rule(*args, **kwargs)

            def wrapped_decorate(ruleinfo):
                freeze_ri(ruleinfo)
                freeze_ri(getattr(getattr(wf, "modifier", None), "ruleinfo_overwrite", None))
                return decorate(ruleinfo)

            return wrapped_decorate

        wrapped_rule._snakemolt_wrapped = True
        wf.rule = wrapped_rule

    def _install_proxy_tracker(self) -> None:
        """Retain overwritten ``RuleProxy`` objects when ``use rule`` copies a ``name:`` directive."""
        rules_ns = (getattr(self.workflow, "globals", None) or {}).get("rules")
        orig = getattr(rules_ns, "_register_rule", None)
        proxies = getattr(rules_ns, "_rules", None)
        if not (callable(orig) and isinstance(proxies, dict)) or getattr(orig, "_snakemolt_wrapped", False):
            return
        seen = self._seen_proxies

        def tracked_register(name, proxy):
            prev = proxies.get(name)
            if prev is not None and prev is not proxy:
                seen[id(prev)] = prev
            return orig(name, proxy)

        tracked_register._snakemolt_wrapped = True
        rules_ns._register_rule = tracked_register

    def _snapshot_proxies(self) -> None:
        for g in _workflow_namespaces(self.workflow, {}):
            proxies = getattr(g.get("rules"), "_rules", None)
            if isinstance(proxies, dict):
                for proxy in proxies.values():
                    self._seen_proxies[id(proxy)] = proxy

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

        RunRecorder(self).register()
        self._finalized = True

    def _guard_partial_metadata(self) -> None:
        """Force any non-needrun job whose outputs only partially have Snakemake metadata.

        Snakemake skips params/code/input rerun checks whenever ``has_metadata(job)`` is False
        (any output of the active job lacks a metadata record), even when sibling outputs already
        exist with metadata. Wrapping ``dag.update_needrun`` before ``_build_dag`` ensures
        partial-metadata jobs are forced BEFORE Snakemake calculates priorities, groups, and
        scheduler readiness—both on initial DAG build and after checkpoint updates.
        """
        wf = self.workflow
        orig_build = getattr(wf, "_build_dag", None)
        if not callable(orig_build):
            return

        def wrap_dag(dag) -> None:
            if dag is None or getattr(dag, "_snakemolt_guarded", False):
                return
            orig_update = getattr(dag, "update_needrun", None)
            if not callable(orig_update):
                return
            warned: set[tuple[str, tuple[str, ...]]] = set()

            async def wrapped_update_needrun(create_inventory=False):
                await orig_update(create_inventory=create_inventory)
                persistence = getattr(wf, "persistence", None)
                if persistence is None:
                    return
                forced = []
                script_forced = []
                triggers = {str(getattr(t, "name", t)).lower() for t in (getattr(wf, "rerun_triggers", None) or ())}
                check_scripts = bool(self.effective_scripts) and "code" in triggers
                claims_cache = None
                meta_cache = None
                wd = Path.cwd()
                from . import runs as _runs

                for job in list(dag.jobs):
                    if dag.needrun(job) or not job.output or job in dag._finished:
                        continue
                    if dag.rules_allowed_for_needrun and job.rule.name not in dag.rules_allowed_for_needrun:
                        continue
                    has_meta = [f for f in job.output if persistence.metadata(f) is not None]
                    missing_meta = [f for f in job.output if persistence.metadata(f) is None]
                    if has_meta and missing_meta:
                        forced.append((job, missing_meta))
                        continue
                    # Also without any metadata (after --cleanup-metadata or --drop-metadata):
                    # Snakemake then compares only script mtimes, which a same-timestamp edit or a
                    # rebinding to an older file slips past.
                    if check_scripts:
                        root = self.override_plan.root_of(job.rule.name)
                        cur_script = self.effective_scripts.get(root)
                        if cur_script is None:
                            continue
                        if claims_cache is None:
                            claims_cache = {}
                            try:
                                for _rf, rec, writer, _inh in _runs.latest_writers(wd):
                                    claims_cache[writer["path"]] = (rec, writer)
                            except SnakemoltError:
                                claims_cache = {}
                            meta_cache = dict(_runs.metadata_records(wd))
                        is_managed = cur_script.get("owner") != "shared"
                        reason_msg = None
                        for f in job.output:
                            out_str = str(f)
                            claim = claims_cache.get(out_str)
                            if claim is None:
                                if is_managed:
                                    reason_msg = "no run record with script identity for private script binding"
                                    break
                                continue
                            rec, writer = claim
                            meta = meta_cache.get(out_str)
                            prob = _runs.writer_problem(wd / out_str, writer, meta)
                            # The claim still names the output's script when Snakemake's metadata is
                            # gone but the output is the recorded one, or after --touch ("unknown").
                            usable = prob is None or writer.get("state") == "unknown" or (
                                meta is None and writer.get("state") == "recorded"
                                and writer.get("output_stamp")
                                and _runs.output_stamp(wd / out_str) == writer["output_stamp"]
                            )
                            if not usable:
                                if is_managed:
                                    reason_msg = f"unconfirmed writer ({prob}) for private script binding"
                                    break
                                continue
                            prev = writer.get("script") if isinstance(writer.get("script"), dict) else None
                            if prev is None and isinstance(rec.get("scripts"), dict):
                                prev = rec["scripts"].get(root)
                            if isinstance(prev, dict) and prev.get("sha256"):
                                if prev["sha256"] != cur_script.get("sha256"):
                                    reason_msg = (
                                        f"script content changed ({prev.get('path')} -> {cur_script.get('path')})"
                                    )
                                    break
                            elif is_managed:
                                reason_msg = "no recorded script identity for private script binding"
                                break
                        if reason_msg is not None:
                            script_forced.append((job, reason_msg))
                if not forced and not script_forced:
                    return
                for job, missing_meta in forced:
                    dag.forcefiles.update(job.output)
                    key = (job.rule.name, tuple(str(f) for f in missing_meta))
                    if key not in warned:
                        warned.add(key)
                        shown = ", ".join(str(f) for f in missing_meta[:3]) + (", ..." if len(missing_meta) > 3 else "")
                        _warn(
                            f"forcing rule '{job.rule.name}' because its outputs have partial metadata "
                            f"(missing metadata for {shown}); downstream jobs will also rerun."
                        )
                for job, reason_msg in script_forced:
                    dag.forcefiles.update(job.output)
                    key = ("script", job.rule.name, reason_msg)
                    if key not in warned:
                        warned.add(key)
                        _warn(
                            f"forcing rule '{job.rule.name}' because {reason_msg}; downstream jobs will also rerun."
                        )
                await orig_update(create_inventory=False)

            dag.update_needrun = wrapped_update_needrun
            dag._snakemolt_guarded = True

        def wrapped_build_dag():
            dag = getattr(wf, "dag", None) or getattr(wf, "_dag", None)
            wrap_dag(dag)
            orig_build()

        wf._build_dag = wrapped_build_dag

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
        wf = self.workflow
        groups = self.override_plan.ruleorder_groups()
        if not groups:
            return
        try:
            registry, order, local = wf._rules, wf._ruleorder.order, wf._localrules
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
            wf, replaced, registry, newest, extra_proxies=self._seen_proxies.values()
        )
        for name in newest:
            registry.pop(name, None)
        wf._rules = _RuleRegistry(registry, newest)
        if getattr(wf, "default_target", None) in newest:
            wf.default_target = newest[wf.default_target]
        for rule in wf.rules:
            _rebind_rule(rule, replaced, registry, newest, collection_refs)
        for old_name, old_rule in replaced.items():
            if getattr(old_rule, "is_checkpoint", False):
                registry[newest[old_name]].is_checkpoint = True
        _rebind_proxies(wf, replaced, registry, newest)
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


def _match_moved_output(item, old_out, new_out):
    """Map an input ``item`` from ``old_out`` to the corresponding output in ``new_out``.

    Named outputs match by name first (including multi-file named slices of unchanged length),
    so swapping or shifting output paths between named outputs follows the name rather than
    colliding on the old path. A named multi-file output whose length changed returns
    ``("length_changed", name, old_len, new_len)`` unless rebound as a whole named collection
    in ``_rebind_rule``. Unnamed outputs match by exact path, then by position when the
    output count is unchanged. Returns ``("ok", old_item, target)`` or an error tuple/None.
    """
    index = next((i for i, o in enumerate(old_out) if str(o) == str(item)), None)
    if index is None:
        if any(str(o) == str(item) for o in new_out):
            return ("ok", None, item)
        return None
    name, offset, old_len = _output_slot(old_out, index)
    if name is not None:
        sl = _named_slice(new_out, name)
        if sl is not None:
            n_start, n_end = sl
            new_len = n_end - n_start
            if new_len == old_len:
                return ("ok", old_out[index], new_out[n_start + offset])
            return ("length_changed", name, old_len, new_len)
        # Name dropped in the override: only match an unnamed output, never a differently named one.
        for j, o in enumerate(new_out):
            if str(o) == str(item) and _output_slot(new_out, j)[0] is None:
                return ("ok", old_out[index], o)
        if len(new_out) == len(old_out) and _output_slot(new_out, index)[0] is None:
            return ("ok", old_out[index], new_out[index])
        return None
    for j, o in enumerate(new_out):
        if str(o) == str(item) and _output_slot(new_out, j)[0] is None:
            return ("ok", old_out[index], o)
    if len(new_out) == len(old_out) and _output_slot(new_out, index)[0] is None:
        return ("ok", old_out[index], new_out[index])
    for o in new_out:
        if str(o) == str(item):
            return ("ok", old_out[index], o)
    if len(new_out) == len(old_out):
        return ("ok", old_out[index], new_out[index])
    return None


def _modifies_prefixes(pm) -> bool:
    """Whether a Snakemake ``PathModifier`` (or any inner modifier) rewrites path prefixes."""
    while pm is not None:
        if getattr(pm, "prefix", None) or getattr(pm, "_prefix_replacements", None):
            return True
        pm = getattr(pm, "inner_modifier", None)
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
    own = {k: v for k, v in getattr(item, "flags", {}).items() if k not in old_flags}
    return _clone_iofile(target, rule, extra_flags=own, skip_prefix=skip_prefix)


def _workflow_namespaces(wf, replaced: dict) -> list[dict]:
    namespaces = []
    seen: set[int] = set()
    for g in (getattr(wf, "globals", None),
              *(getattr(r, "module_globals", None) for r in (*(getattr(wf, "rules", ()) or ()), *replaced.values()))):
        if isinstance(g, dict) and id(g) not in seen:
            seen.add(id(g))
            namespaces.append(g)
    return namespaces


def _collect_proxy_refs(wf, replaced: dict, registry: dict, newest: dict[str, str],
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
    for g in _workflow_namespaces(wf, replaced):
        proxies = getattr(g.get("rules"), "_rules", None)
        if isinstance(proxies, dict):
            all_proxies.extend(proxies.values())
    for proxy in all_proxies:
        old_rule = getattr(proxy, "rule", None)
        rname = getattr(old_rule, "name", None)
        if rname not in newest:
            continue
        old_out = proxy.__dict__.get("_output")
        if old_out is None:
            old_out = proxy.__dict__.get("output")
        if old_out is None:
            continue
        new_rule = registry[newest[rname]]
        refs[id(old_out)] = (old_rule, new_rule, None, old_out)
        for attr_name, (_start, end) in old_out._names.items():
            if end is not None:
                sub = getattr(old_out, attr_name, None)
                if sub is not None:
                    refs[id(sub)] = (old_rule, new_rule, attr_name, old_out)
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

    def outputs_of(r):
        if r.name not in proxy_cache:
            proxy_cache[r.name] = RuleProxy(r).output
        return proxy_cache[r.name]

    skip_prefix = _modifies_prefixes(getattr(rule, "input_modifier", None))

    def rewrite(val, *, param=False):
        extra_flags: dict | None = None
        source = val
        if isinstance(val, _TrackedFlagList) and val.is_intact() and id(val._snakemolt_source) in collection_refs:
            source = val._snakemolt_source
            extra_flags = val._snakemolt_flags
        if id(source) in collection_refs:
            old_rule, new_rule, attr_name, old_out = collection_refs[id(source)]
            new_out = outputs_of(new_rule)
            if param and extra_flags is None and (attr_name is None or attr_name in new_out._names):
                # Preserve the named collection for attribute access in params.
                return (new_out if attr_name is None else getattr(new_out, attr_name)), True
            if attr_name is None:
                if len(new_out) != len(old_out):
                    what = (f"{old_out[0]} from rules.{old_rule.name}.output"
                            if len(old_out) == 1 else f"rules.{old_rule.name}.output")
                    raise SnakemoltError(
                        f"Rule '{rule.name}' takes {what}, but override '{new_rule.name}' "
                        f"changes {old_rule.name}'s outputs from {len(old_out)} to {len(new_out)}. "
                        f"Use an input function (lambda wc: rules.{old_rule.name}.output) to "
                        f"follow a changing output set, or select specific named outputs "
                        f"(rules.{old_rule.name}.output.<name>)."
                    )
                return [_clone_iofile(o, new_rule, extra_flags, skip_prefix=skip_prefix) for o in new_out], True
            sl = _named_slice(new_out, attr_name)
            if sl is None:
                raise SnakemoltError(
                    f"Rule '{rule.name}' takes rules.{old_rule.name}.output.{attr_name}, "
                    f"but override '{new_rule.name}' no longer defines output '{attr_name}'."
                )
            n_start, n_end = sl
            return [
                _clone_iofile(o, new_rule, extra_flags, skip_prefix=skip_prefix)
                for o in new_out[n_start:n_end]
            ], True

        if isinstance(val, _IOFile) and getattr(val, "rule", None) is not None and val.rule.name in newest:
            old_rule = val.rule
            old_outs = outputs_of(old_rule)
            if not (any(str(val) == str(o) for o in old_outs) or val in old_rule.output):
                return val, False
            new_rule = registry[newest[old_rule.name]]
            match = _match_moved_output(val, old_outs, outputs_of(new_rule))
            if match is None:
                raise SnakemoltError(
                    f"Rule '{rule.name}' takes {val} from rules.{old_rule.name}.output, but "
                    f"override '{new_rule.name}' changes {old_rule.name}'s outputs and no "
                    f"output of '{new_rule.name}' clearly stands for it. Give the output the "
                    f"same name in both rules (output: name=...), or keep the number of outputs."
                )
            if match[0] == "length_changed":
                _, out_name, old_len, new_len = match
                raise SnakemoltError(
                    f"Rule '{rule.name}' takes {val} from rules.{old_rule.name}.output.{out_name}, "
                    f"but override '{new_rule.name}' changed its length from {old_len} to {new_len}. "
                    f"Static slices or element selections cannot safely follow a resized output "
                    f"list: use an input function (e.g. lambda wc: rules.{old_rule.name}.output."
                    f"{out_name}[:2] or lambda wc: rules.{old_rule.name}.output.{out_name})."
                )
            _, old_item, target = match
            if param:
                return target, True
            return _make_moved_iofile(new_rule, val, old_item, target, skip_prefix=skip_prefix), True

        if param and type(val) is dict:
            mapped = {k: rewrite(v, param=True) for k, v in val.items()}
            if any(changed for _, changed in mapped.values()):
                return {k: v for k, (v, _) in mapped.items()}, True
        if isinstance(val, (list, tuple)):
            changed = False
            items = []
            for sub in val:
                ns, c = rewrite(sub, param=param)
                changed |= c
                items.append(ns)
            if changed:
                return (tuple(items) if isinstance(val, tuple) else items), True
        return val, False

    # Static params are evaluated before overrides load. Update the positional
    # entries and named attributes together, even for rules without inputs.
    params = rule.params
    for i, value in enumerate(params):
        updated, changed = rewrite(value, param=True)
        if changed:
            params[i] = updated
    for name, (start, end) in params._names.items():
        params._set_name(name, start, end)

    ri = getattr(getattr(rule, "ruleinfo", None), "input", None)
    if ri is not None:
        any_changed = False
        new_paths = []
        for p in ri.paths:
            np, c = rewrite(p)
            any_changed |= c
            new_paths.append(np)
        new_kwpaths = {}
        for k, v in ri.kwpaths.items():
            nv, c = rewrite(v)
            any_changed |= c
            new_kwpaths[k] = nv

        has_none_dep = None in rule.dependencies and rule.dependencies[None] in newest
        if not any_changed and not has_none_dep and not any(d in newest for d in rule.dependencies.values()):
            return
        if any_changed:
            none_dep = newest.get(rule.dependencies[None], rule.dependencies[None]) if None in rule.dependencies else None
            rule._input = type(rule.input)()
            rule.dependencies.clear()
            rule.set_input(*new_paths, **new_kwpaths)
            if none_dep is not None:
                rule.dependencies[None] = none_dep
            return
        if has_none_dep:
            rule.dependencies[None] = newest[rule.dependencies[None]]
            return

    # Fallback when ruleinfo.input is unavailable
    to_delete = []
    to_add = {}
    replacements: dict[str, object] = {}
    for item, dep in list(rule.dependencies.items()):
        if dep not in newest:
            continue
        new = registry[newest[dep]]
        old = replaced.get(dep)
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
            _, out_name, old_len, new_len = match
            raise SnakemoltError(
                f"Rule '{rule.name}' takes {item} from rules.{old.name}.output.{out_name}, but override "
                f"'{new.name}' changed its length from {old_len} to {new_len}. Use an input function "
                f"(lambda wc: rules.{old.name}.output.{out_name})."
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


def _rebind_proxies(wf, replaced: dict, registry: dict, newest: dict[str, str]) -> None:
    """Point ``rules.<old>`` and ``checkpoints.<old>`` proxies to the active override."""
    for g in _workflow_namespaces(wf, replaced):
        rules_ns = g.get("rules")
        proxies = getattr(rules_ns, "_rules", None)
        if isinstance(proxies, dict):
            for key, proxy in list(proxies.items()):
                rname = getattr(getattr(proxy, "rule", None), "name", None)
                if rname in newest:
                    proxies[key] = type(proxy)(registry[newest[rname]])
        cp_ns = g.get("checkpoints")
        if cp_ns is not None and hasattr(cp_ns, "__dict__"):
            for attr, val in list(vars(cp_ns).items()):
                rname = getattr(getattr(val, "rule", None), "name", None)
                if rname in newest and hasattr(val, "checkpoints"):
                    target = registry[newest[rname]]
                    target.is_checkpoint = True
                    setattr(cp_ns, attr, type(val)(target, val.checkpoints))
                    if not hasattr(cp_ns, target.name):
                        setattr(cp_ns, target.name, type(val)(target, val.checkpoints))
                    for old_name, new_name in newest.items():
                        if new_name == target.name and not hasattr(cp_ns, old_name):
                            setattr(cp_ns, old_name, type(val)(target, val.checkpoints))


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
    main = Path(workflow.main_snakefile).resolve()
    project = Project(main.parent.parent)
    if not project.settings_file.is_file():
        raise SnakemoltError(
            f"{main} is not a Snakemolt project Snakefile (no {project.settings_file})."
        )
    versions = check_versions(project)
    name = analysis_from_cwd(project)
    _shared_envs(workflow, project)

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
