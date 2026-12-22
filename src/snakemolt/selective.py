"""Selective promotion: move chosen config values to a strict live ancestor.

Unlike full promotion (``snakemolt promote C``), selective promotion:
- targets ``--to ANCESTOR`` (default: the immediate parent) along verified live lineage edges;
- keeps the source live with its original parent;
- removes only the transferred values from the source so future ancestor edits reach it;
- preserves local values equal to the target as intentional pins (reported redundant);
- blocks the entire request if any selected value or affected analysis has a conflict or error;
- never alters intermediate analyses, workflow files, defaults, run records, or outputs.

Rules and private scripts move only with full promotion or by hand.
"""

from __future__ import annotations

import copy
import difflib
import secrets
from dataclasses import dataclass, field
from pathlib import Path
from typing import Literal

from . import lineage, overrides, schema, scripts, yamlio
from .baselines import BaselineResolver
from .errors import SnakemoltError
from .lifecycle import Outcome, ensure_link, files_read_by
from .naming import RESERVED_NAMES, check_name
from .project import Project
from .promote import _leaf_map, _leaves, _set_path
from .resolve import (
    MISSING,
    RESERVED_KEYS,
    AnalysisFile,
    Resolved,
    chain,
    format_config_value,
    get_path,
    parse_analysis,
    parse_pointer,
    pointer,
    read_analysis,
    resolve,
)
from .txn import Transaction, file_digest


# --- request ------------------------------------------------------------------------------


@dataclass(frozen=True)
class SelectiveRequest:
    source: str
    target: str | None
    config_paths: tuple[tuple[str, ...], ...]


def build_request(source: str, target: str | None = None, configs=()) -> SelectiveRequest:
    """Parse and normalize a selective promotion request (rejects empty, duplicates, overlaps)."""
    check_name(source, "source analysis")
    if target is not None:
        if target in RESERVED_NAMES:
            raise SnakemoltError(
                f"Cannot selectively promote into {target!r}: promoting into defaults or reserved names is not supported."
            )
        check_name(target, "target analysis")
    config_paths: list[tuple[str, ...]] = []
    for raw in configs:
        path = parse_pointer(raw)
        for existing_path in config_paths:
            if path == existing_path:
                raise SnakemoltError(f"Duplicate config selector {pointer(path)!r}.")
            if path[:len(existing_path)] == existing_path or existing_path[:len(path)] == path:
                raise SnakemoltError(f"Overlapping config selectors {pointer(existing_path)!r} and {pointer(path)!r}.")
        config_paths.append(path)
    if not config_paths:
        raise SnakemoltError("Selective promotion requires at least one --config selector.")
    return SelectiveRequest(source=source, target=target, config_paths=tuple(config_paths))


# --- config edits -------------------------------------------------------------------------


def _empty_map_paths(data, path=()) -> set[tuple[str, ...]]:
    out: set[tuple[str, ...]] = set()
    if isinstance(data, dict):
        if not data and path:
            out.add(path)
        for key, value in data.items():
            out |= _empty_map_paths(value, path + (key,))
    return out


def _delete_and_prune(data: dict, path: tuple[str, ...], pre_existing_empty: set[tuple[str, ...]]) -> None:
    current_mapping: dict = data
    stack: list[tuple[dict, str, tuple[str, ...]]] = []
    for i, key in enumerate(path[:-1]):
        stack.append((current_mapping, key, path[: i + 1]))
        current_mapping = current_mapping[key]
    del current_mapping[path[-1]]
    for parent, key, ancestor_path in reversed(stack):
        if ancestor_path[0] in RESERVED_KEYS:
            break
        if isinstance(parent.get(key), dict) and not parent[key] and ancestor_path not in pre_existing_empty:
            del parent[key]
        else:
            break


def _config_lookup_detail(data: dict, path: tuple[str, ...]) -> tuple[str, object, str | None]:
    """Walk ``path`` in ``data``.

    Returns ``("found", val, None)``, ``("list_index", None, parent_ptr)``,
    ``("scalar_parent", None, parent_ptr)``, or ``("missing", None, None)``.
    """
    current_value: object = data
    for i, segment in enumerate(path):
        if isinstance(current_value, list):
            return "list_index", None, pointer(path[:i])
        if not isinstance(current_value, dict):
            return "scalar_parent", None, pointer(path[:i])
        if segment not in current_value:
            return "missing", None, None
        current_value = current_value[segment]
    return "found", current_value, None


# --- plan dataclasses ---------------------------------------------------------------------


@dataclass
class SelectedValue:
    path: tuple[str, ...]
    status: Literal["move", "redundant", "blocked"]
    reason: str = ""
    value: object = MISSING
    target_value: object = MISSING  # the target's effective value before promotion
    target_origin: str | None = None
    baseline_value: object = MISSING
    baseline_source: str | None = None

    @property
    def pointer(self) -> str:
        return pointer(self.path)


@dataclass
class AnalysisImpact:
    name: str
    category: str  # adopt | keep | locally_overridden | frozen | unaffected | blocked
    keys: list[tuple[str, object, object]] = field(default_factory=list)  # pointer, before, after
    overridden_items: list[str] = field(default_factory=list)


@dataclass
class SelectivePlan:
    source: str
    target: str
    source_parent: str
    edge_chain: list[str]  # [target, ..., source]
    selected: list[SelectedValue] = field(default_factory=list)
    blocked: list[str] = field(default_factory=list)
    writes: dict[Path, str] = field(default_factory=dict)
    retained_private: list[str] = field(default_factory=list)
    input_hashes: dict[Path, str | None] = field(default_factory=dict)
    impacts: list[AnalysisImpact] = field(default_factory=list)
    diffs: list[str] = field(default_factory=list)
    live_affected: list[str] = field(default_factory=list)

    @property
    def is_blocked(self) -> bool:
        return bool(self.blocked) or any(item.status == "blocked" for item in self.selected)

    @property
    def moves(self) -> list[SelectedValue]:
        return [item for item in self.selected if item.status == "move"]


# --- target validation --------------------------------------------------------------------


def _validate_target_and_chain(
    project: Project, source: str, requested_target: str | None
) -> tuple[AnalysisFile, str, list[str]]:
    if not project.exists(source):
        raise SnakemoltError(
            f"Source analysis {source!r} does not exist (no exact match for {project.rel(project.analysis_file(source))})."
        )
    source_analysis_file = read_analysis(project, source)
    if source_analysis_file.frozen:
        raise SnakemoltError(f"{source!r} is frozen; only live analyses can be selectively promoted.")
    if source_analysis_file.parent is None:
        raise SnakemoltError(
            f"{source!r} has no parent. Promoting into config/defaults.yaml is not supported."
        )
    target = requested_target if requested_target is not None else source_analysis_file.parent
    if target in RESERVED_NAMES:
        raise SnakemoltError(f"Cannot selectively promote into reserved target {target!r}.")
    if target == source:
        raise SnakemoltError(f"Cannot selectively promote {source!r} into itself.")
    if not project.exists(target):
        raise SnakemoltError(
            f"Target analysis {target!r} does not exist (check exact spelling for {project.rel(project.analysis_file(target))})."
        )
    target_analysis_file = read_analysis(project, target)
    if target_analysis_file.frozen:
        raise SnakemoltError(
            f"Target analysis {target!r} is frozen; selective promotion requires a live ancestor."
        )
    source_chain = chain(project, source)
    names = [analysis_file.name for analysis_file in source_chain]
    if target not in names:
        # Explain frozen boundary or descendant if applicable.
        if source_chain[0].frozen:
            current_ancestor = source_chain[0].frozen_from
            seen = {source_chain[0].name}
            while current_ancestor and current_ancestor not in seen:
                if current_ancestor == target:
                    raise SnakemoltError(
                        f"Cannot promote {source!r} to {target!r}: path crosses frozen boundary at "
                        f"{source_chain[0].name!r}."
                    )
                seen.add(current_ancestor)
                try:
                    chain_file = read_analysis(project, current_ancestor)
                    current_ancestor = chain_file.frozen_from if chain_file.frozen else chain_file.parent
                except SnakemoltError:
                    break
        try:
            target_chain_names = [analysis_file.name for analysis_file in chain(project, target)]
            if source in target_chain_names:
                raise SnakemoltError(
                    f"Target {target!r} is a descendant of {source!r}, not an ancestor."
                )
        except SnakemoltError as e:
            if "is a descendant of" in str(e):
                raise
        raise SnakemoltError(
            f"Target {target!r} is not a strict live ancestor of {source!r} "
            f"(current live chain: {' -> '.join(names)})."
        )
    target_index = names.index(target)
    edge_chain = source_chain[target_index:]
    if any(analysis_file.frozen for analysis_file in edge_chain):
        frozen_names = [analysis_file.name for analysis_file in edge_chain if analysis_file.frozen]
        raise SnakemoltError(
            f"Cannot traverse frozen analysis ({', '.join(frozen_names)}) between {source!r} and {target!r}."
        )
    # Verify every traversed live edge against recorded parentage.
    for analysis_file in edge_chain[1:]:
        lineage_path = project.lineage_file(analysis_file.name)
        if not project.exact_exists(lineage_path):
            raise SnakemoltError(
                f"Cannot verify live edge {analysis_file.parent} -> {analysis_file.name}: missing {project.rel(lineage_path)} "
                "(only analyses created with 'snakemolt derive' have recorded parentage)."
            )
        edge_lineage = lineage.load(project, analysis_file.name)
        if not isinstance(edge_lineage, dict) or edge_lineage.get("analysis") != analysis_file.name:
            raise SnakemoltError(
                f"Lineage file {project.rel(lineage_path)} does not match analysis {analysis_file.name!r}."
            )
        derivation = edge_lineage.get("derived") or {}
        if derivation.get("parent") != analysis_file.parent:
            raise SnakemoltError(
                f"Cannot verify live edge {analysis_file.parent} -> {analysis_file.name}: {project.rel(project.analysis_file(analysis_file.name))} "
                f"sets parent {analysis_file.parent!r}, but {project.rel(lineage_path)} records derived parent {derivation.get('parent')!r}."
            )
    return source_analysis_file, target, names[target_index:]


# --- planning -----------------------------------------------------------------------------


def _ineligible(source: AnalysisFile, resolved_source: Resolved, path: tuple[str, ...]) -> str | None:
    """Why the source has no value of its own to move at ``path``, or None."""
    norm = pointer(path)
    lookup_kind, value, stop_pointer = _config_lookup_detail(source.data, path)
    if lookup_kind == "missing":
        inherited_kind, _value, inherited_stop_pointer = _config_lookup_detail(resolved_source.config, path)
        if inherited_kind == "found":
            origin = resolved_source.origins.get(path, "an ancestor or defaults")
            return f"Config pointer {norm!r} is inherited ({origin}), not explicitly owned by {source.name}."
        if inherited_kind != "list_index":
            return f"Config pointer {norm!r} is not set in {source.name}."
        lookup_kind, stop_pointer = inherited_kind, inherited_stop_pointer
    if lookup_kind == "list_index":
        return f"Config pointer {norm!r} indexes into a list at {stop_pointer!r}; select the whole list instead."
    if lookup_kind == "scalar_parent":
        return (
            f"Config pointer {norm!r} cannot descend through non-mapping value at {stop_pointer!r} in {source.name}."
        )
    if isinstance(value, dict):
        leaves = sorted(pointer(path + leaf_path) for leaf_path, _ in _leaves(value))
        if not leaves:
            return f"Config pointer {norm!r} addresses an empty mapping with no eligible leaf pointers."
        return (
            f"Config pointer {norm!r} addresses a mapping, not a leaf value. "
            f"Select individual leaf pointers instead: {', '.join(leaves)}."
        )
    return None


def _shape_change(target_config: dict, resolved_target: Resolved, path: tuple[str, ...]) -> str | None:
    """Why setting ``path`` would replace a mapping, or a value on the way to it, in the target."""
    for config in (target_config, resolved_target.config):
        for length in range(1, len(path)):
            value = get_path(config, path[:length], MISSING)
            if value is not MISSING and not isinstance(value, dict):
                return (
                    f"Promoting {pointer(path)!r} would replace non-mapping value at {pointer(path[:length])!r} "
                    f"in {resolved_target.name}."
                )
        if isinstance(get_path(config, path, MISSING), dict):
            return (
                f"Promoting {pointer(path)!r} would replace mapping at {pointer(path)!r} in {resolved_target.name} "
                "with a non-mapping value."
            )
    return None


def _select_value(
    source: AnalysisFile,
    resolved_source: Resolved,
    target_config: dict,
    resolved_target: Resolved,
    baselines: BaselineResolver,
    path: tuple[str, ...],
) -> SelectedValue:
    """Three-way comparison of one selected value: baseline, target now, source."""
    reason = _ineligible(source, resolved_source, path) or _shape_change(target_config, resolved_target, path)
    if reason:
        return SelectedValue(path, "blocked", reason)
    target = resolved_target.name
    value = copy.deepcopy(get_path(source.data, path))
    target_value = get_path(resolved_target.config, path, MISSING)
    target_origin = resolved_target.origins.get(path) if target_value is not MISSING else None
    item = SelectedValue(path, "blocked", value=value, target_value=target_value, target_origin=target_origin)
    if target_value is not MISSING and yamlio.values_equal(value, target_value):
        item.status = "redundant"
        item.reason = (
            f"{target} already has {item.pointer} = {format_config_value(value)}; leaving {source.name}'s "
            "local pin untouched."
        )
        return item
    baseline, item.baseline_source, baseline_error = baselines.config_baseline(path)
    if baseline is None:
        item.reason = f"{item.pointer}: {baseline_error}"
        return item
    item.baseline_value = baseline["value"] if baseline.get("present") else MISSING
    baseline_origin = baseline.get("origin")
    if yamlio.values_equal(target_value, item.baseline_value):
        if baseline_origin is None or target_origin == baseline_origin:
            item.status = "move"
        else:
            item.reason = (
                f"Conflict at {item.pointer}: ownership in {target} changed from {baseline_origin!r} to "
                f"{target_origin!r} since baseline ({item.baseline_source}) even though value stayed "
                f"{format_config_value(target_value)}."
            )
    elif yamlio.values_equal(value, item.baseline_value):
        item.reason = (
            f"Stale reversal at {item.pointer}: {source.name} has baseline value {format_config_value(value)}, "
            f"while {target} changed it to {format_config_value(target_value)} (since {item.baseline_source})."
        )
    else:
        item.reason = (
            f"Conflict at {item.pointer}: baseline {format_config_value(item.baseline_value)} "
            f"({item.baseline_source}), {target} now {format_config_value(target_value)}, "
            f"{source.name} proposes {format_config_value(value)}."
        )
    return item


def make_selective_plan(project: Project, request: SelectiveRequest) -> SelectivePlan:
    """Build a complete, read-only selective promotion plan in memory."""
    source_analysis, target, edge_chain = _validate_target_and_chain(project, request.source, request.target)
    source = request.source
    plan = SelectivePlan(source, target, source_analysis.parent, edge_chain)
    resolved_source, resolved_target = resolve(project, source), resolve(project, target)
    plan.input_hashes = {
        input_path: file_digest(input_path)
        for input_path in (
            *files_read_by(project, resolved_source),
            *files_read_by(project, resolved_target),
            *(project.lineage_file(analysis_name) for analysis_name in edge_chain),
            *schema.schema_files(project),
        )
    }

    configs = {name: yamlio.load(project.analysis_file(name)) for name in (source, target)}
    baselines = BaselineResolver(project, source, target)
    plan.selected = [
        _select_value(source_analysis, resolved_source, configs[target], resolved_target, baselines, path)
        for path in request.config_paths
    ]

    # the two edited files
    pre_existing_empty = _empty_map_paths(configs[source])
    for item in plan.moves:
        _set_path(configs[target], item.path, item.value)
        _delete_and_prune(configs[source], item.path, pre_existing_empty)
    if plan.moves:
        for name, config in configs.items():
            config_path = project.analysis_file(name)
            before = config_path.read_text()
            after = yamlio.render_preserving(before, config)
            if not yamlio.values_equal(yamlio.loads(after), config):
                plan.blocked.append(f"Internal check failed: rendered {project.rel(config_path)} does not round-trip cleanly.")
            plan.writes[config_path] = after
    edited = {name: parse_analysis(name, config) for name, config in configs.items()}

    def loader(loader_project, name):
        return edited[name] if name in edited else read_analysis(loader_project, name)

    _check_source_after(plan, resolved_source, resolve(project, source, loader=loader), edited, loader, project)
    _add_impacts(project, plan, loader)

    plan.retained_private = [pointer(path) for path, _value in _leaves(edited[source].data)]
    source_rules = overrides.plan(project, resolved_source)
    plan.retained_private += [
        version.name
        for _root, versions in sorted(source_rules.versions.items())
        for version in versions
        if version.analysis == source and not version.copied
    ]
    plan.retained_private += [name for name, owner, _file in sorted(source_rules.new_rules) if owner == source]
    plan.retained_private += [f"script:{rule}" for rule in sorted(scripts.load_manifest(project, source))]

    plan.blocked = list(dict.fromkeys(plan.blocked))
    if not plan.is_blocked:
        for config_path, after in sorted(plan.writes.items()):
            rel = project.rel(config_path)
            plan.diffs.append(
                "".join(
                    difflib.unified_diff(
                        config_path.read_text().splitlines(keepends=True),
                        after.splitlines(keepends=True),
                        fromfile=f"a/{rel}",
                        tofile=f"b/{rel}",
                    )
                )
            )
    return plan


def _check_source_after(
    plan: SelectivePlan, before: Resolved, after: Resolved, edited: dict[str, AnalysisFile], loader, project: Project
) -> None:
    """The source must inherit every moved value from the target and keep every other value."""
    source, target = plan.source, plan.target
    for item in plan.moves:
        inherited = get_path(after.config, item.path, MISSING)
        origin = after.origins.get(item.path)
        if yamlio.values_equal(inherited, item.value) and origin == f"analysis:{target}":
            continue
        maskers = [
            name
            for name in plan.edge_chain[1:-1]
            if get_path(loader(project, name).data, item.path, MISSING) is not MISSING
        ]
        if maskers:
            masker = maskers[-1]
            plan.blocked.append(
                f"Promoting {item.pointer} to {target!r} is masked by intermediate analysis {masker!r} "
                f"(so {source!r} resolves to {format_config_value(inherited)} from {origin}). "
                f"Promote to {masker!r} first or reconcile {masker!r} manually."
            )
        else:
            plan.blocked.append(
                f"After removing {item.pointer} from {source!r}, it would resolve to "
                f"{format_config_value(inherited)} ({origin}) instead of {format_config_value(item.value)} "
                f"from {target!r}."
            )
    moved_paths = {item.path for item in plan.moves}
    for path, value in _leaf_map(before.config).items():
        value_after = get_path(after.config, path, MISSING)
        if path not in moved_paths and not yamlio.values_equal(value_after, value):
            plan.blocked.append(
                f"Source {source!r} would lose unselected setting {pointer(path)} "
                f"({format_config_value(value)} -> {format_config_value(value_after)})."
            )


def _add_impacts(project: Project, plan: SelectivePlan, loader) -> None:
    """Classify every analysis by what the promotion changes for it, and validate the affected ones."""
    source, target = plan.source, plan.target
    defaults = yamlio.load(project.defaults_file) if project.defaults_file.is_file() else {}
    try:
        composed = schema.compose(project)
    except SnakemoltError as e:
        plan.blocked.append(str(e))
        composed = None
    for name in project.analyses():
        try:
            before, after = resolve(project, name), resolve(project, name, loader=loader)
        except SnakemoltError as e:
            plan.blocked.append(f"Cannot inspect analysis {name!r}: {e}")
            plan.impacts.append(AnalysisImpact(name, "blocked"))
            continue
        inherits_target, inherits_source = target in before.chain, source in before.chain
        if inherits_target and name not in (source, target):
            plan.live_affected.append(name)

        schema_problems = []
        if composed is not None and inherits_target:
            try:
                known = [] if name in (source, target) else schema.problems(before.config, composed, defaults)
                schema_problems = [
                    problem for problem in schema.problems(after.config, composed, defaults) if problem not in known
                ]
            except SnakemoltError as e:
                plan.blocked.append(str(e))
            if schema_problems:
                plan.blocked.append(f"{name}'s configuration would not validate: " + "; ".join(schema_problems))

        before_leaves, after_leaves = _leaf_map(before.config), _leaf_map(after.config)
        keys = [
            (pointer(path), before_leaves.get(path, MISSING), after_leaves.get(path, MISSING))
            for path in sorted(
                set(before_leaves) | set(after_leaves), key=lambda key_path: [str(segment) for segment in key_path]
            )
            if not yamlio.values_equal(before_leaves.get(path, MISSING), after_leaves.get(path, MISSING))
        ]
        overridden = [
            item.pointer
            for item in plan.moves
            if inherits_target and not inherits_source and after.origins.get(item.path) != f"analysis:{target}"
        ]
        if schema_problems:
            category = "blocked"
        elif inherits_source:
            category = "keep"
        elif inherits_target:
            category = "adopt" if keys else "locally_overridden" if overridden else "unaffected"
        elif before.frozen or before.base.startswith("frozen:"):
            category = "frozen"
        else:
            category = "unaffected"
        plan.impacts.append(AnalysisImpact(name, category, keys, overridden))


# --- rendering ----------------------------------------------------------------------------


def render_selective(plan: SelectivePlan, *, preview: bool = True) -> str:
    source, target = plan.source, plan.target
    show = format_config_value
    moved = ", ".join(f"{item.pointer}: {show(item.target_value)} -> {show(item.value)}" for item in plan.moves)
    lines = [f"Selective promotion  {source} -> {target}", f"Move                 {moved or '(none)'}"]
    adopt = [impact.name for impact in plan.impacts if impact.category == "adopt"]
    if adopt:
        lines.append(f"Adopt correction     {', '.join(adopt)}")
    keep = [impact.name for impact in plan.impacts if impact.category == "keep"]
    if keep and plan.moves:
        via = plan.edge_chain[1]
        inherits = f"{source} (now inherits " + (f"from {target})" if via == source else f"through {via})")
        lines.append(
            "Keep correction      " + ", ".join(inherits if name == source else name for name in keep)
        )
    local_overrides = [
        f"{impact.name} ({', '.join(impact.overridden_items)})" for impact in plan.impacts if impact.overridden_items
    ]
    if local_overrides:
        lines.append("Locally overridden   " + ", ".join(local_overrides))
    lines.append(f"Keep private in {source}    {', '.join(plan.retained_private) or '(none)'}")
    redundant = [item.pointer for item in plan.selected if item.status == "redundant"]
    if redundant:
        lines.append("Redundant (kept)     " + ", ".join(redundant))
    outside = [impact.name for impact in plan.impacts if impact.category in ("frozen", "unaffected")]
    if outside:
        lines.append(f"Outside live chain   {', '.join(outside)}")
    lines.append(f"Source after apply   {source} remains live, parent {plan.source_parent}")

    lines += ["", "Selected values:"]
    for item in plan.selected:
        if item.status == "move":
            lines.append(
                f"  [move] {item.pointer}: {target} {show(item.target_value)} ({item.target_origin or 'unset'}) "
                f"-> {show(item.value)} (analysis:{target}); baseline {show(item.baseline_value)} "
                f"({item.baseline_source})"
            )
        else:
            lines.append(f"  [{item.status}] {item.pointer}: {item.reason}")

    changed = [impact for impact in plan.impacts if impact.keys]
    if changed:
        lines += ["", "Effective impacts:"]
        for impact in changed:
            values = "; ".join(f"{key}: {show(before)} -> {show(after)}" for key, before, after in impact.keys)
            lines.append(f"  {impact.name} [{impact.category}]: {values}")

    if plan.is_blocked:
        lines += ["", "Conflicts / blockers:"]
        lines += [f"  {item.pointer}: {item.reason}" for item in plan.selected if item.status == "blocked"]
        lines += [f"  {blocker}" for blocker in plan.blocked]
        lines.append("Status               BLOCKED (no files changed)")
        return "\n".join(lines)
    lines += ["", "Conflicts            none"]
    if plan.diffs:
        lines += ["", "File diffs:", *(diff_text.rstrip("\n") for diff_text in plan.diffs)]
    if preview:
        lines.append("Preview only         no files changed")
    return "\n".join(lines)


# --- apply --------------------------------------------------------------------------------


def _item_record(item: SelectedValue, source: str, target: str) -> dict:
    present = item.target_value is not MISSING
    return {
        "kind": "config",
        "selector": item.pointer,
        "old_owner": source,
        "new_owner": target,
        "baseline_source": item.baseline_source,
        "before_target": {
            "present": present,
            "value": copy.deepcopy(item.target_value) if present else None,
            "origin": item.target_origin,
        },
        "after_target": {"present": True, "value": copy.deepcopy(item.value), "origin": f"analysis:{target}"},
        "source_value": copy.deepcopy(item.value),
    }


def promote_selective(project: Project, request: SelectiveRequest, *, apply: bool = True) -> tuple[Outcome, int]:
    """Preview or atomically apply a selective promotion. Returns ``(Outcome, exit_code)``."""
    if not apply:
        plan = make_selective_plan(project, request)
        return Outcome(render_selective(plan, preview=True)), (2 if plan.is_blocked else 0)

    operation_label = f"promote {request.source} --to {request.target or 'parent'} (selective)"
    with Transaction(project, operation_label) as transaction:
        plan = make_selective_plan(project, request)
        text = render_selective(plan, preview=False)
        if plan.is_blocked:
            raise SnakemoltError(text)
        if not plan.moves:
            return Outcome(
                text + "\n\nAll selected values already match the target (local pins preserved); no files changed."
            ), 0

        source, target = plan.source, plan.target
        # Every analysis whose state the plan checked: an uncommitted edit there could hide a
        # conflict that the committed file brings back.
        transaction.require_clean(
            [
                input_path
                for analysis_name in (source, target, *plan.live_affected)
                for input_path in files_read_by(project, resolve(project, analysis_name))
            ]
            + schema.schema_files(project)
            + [project.lineage_file(analysis_name) for analysis_name in plan.edge_chain],
            reason="selective promotion requires clean tracked inputs and destinations",
        )
        transaction.require_not_running([source, target, *plan.live_affected])
        transaction.expected_digests = dict(plan.input_hashes)
        for path, text_after in plan.writes.items():
            transaction.write(path, text_after)

        common = dict(
            transfer_id=secrets.token_hex(8),
            chain=list(plan.edge_chain),
            selectors=[f"config:{item.pointer}" for item in plan.moves],
            items=[_item_record(item, source, target) for item in plan.moves],
            file_hashes={
                project.rel(path): scripts.sha256_bytes(text_after.encode("utf-8"))
                for path, text_after in sorted(plan.writes.items())
            },
        )
        events = {
            source: lineage.event(project, "selective_promote", source=source, into=target, **common),
            target: lineage.event(project, "selective_promoted_into", **{"from": source}, target=target, **common),
        }
        for name, lineage_event in events.items():
            record = lineage.load(project, name) or lineage.empty(name)
            record.setdefault("events", []).append(lineage_event)
            transaction.write(project.lineage_file(name), lineage.dumps(record))

    notes = [text, *(link_note for name in (target, source) if (link_note := ensure_link(project, name)))]
    rerun = [f"results/{impact.name}" for impact in plan.impacts if impact.category == "adopt"]
    if rerun:
        notes.append(
            "Promotion updated definitions only (no jobs ran and no past results were modified). "
            f"To inspect reruns: 'snakemake -n' in {', '.join(rerun)}."
        )
    changed = sorted([*plan.writes, project.lineage_file(source), project.lineage_file(target)])
    moved = ", ".join(item.pointer for item in plan.moves)
    return Outcome(
        f"Selectively promoted {len(plan.moves)} item(s) from {source} into {target}; {source} remains live (parent {plan.source_parent}).",
        changed=changed,
        commit_message=f"Selectively promote {source} -> {target}: {moved}",
        notes=notes,
    ), 0


__all__ = ["SelectivePlan", "SelectiveRequest", "build_request", "make_selective_plan", "promote_selective"]
