"""``promote C``: move a live child's changes into its live parent; the child then freezes.

Configuration, a three-way comparison per key the child sets, against the parent's effective
value when the child was derived, or the value the child last promoted selectively (the baseline):

* the parent kept the baseline value      -> the child's value moves to the parent;
* the child's value equals the baseline   -> nothing to move (the parent's value stays);
* both changed it, to different values    -> conflict: refused unless ``--accept-conflicts``,
                                             which keeps the child's value.

Rule overrides: the child's own rule file moves to the end of the parent's, with every rule the
child owns renamed from ``_<child>`` to ``_<parent>``. Version 1 stops when a child's override
extends a version the parent owns (the two ``with:`` blocks have to be merged by hand).

The preview lists the parent and every other analysis whose effective configuration or rules
change, and those that would stop on competing overrides. The child freezes at its pre-promotion
state (``frozen_from: <parent>``). No outputs are copied or validated.
"""

from __future__ import annotations

import copy
import io
import os
import tokenize
from dataclasses import dataclass, field
from pathlib import Path

from . import lineage, overrides, schema, scripts, yamlio
from .baselines import BaselineResolver
from .errors import SnakemoltError
from .lifecycle import Outcome, ensure_link, files_read_by, freeze_changes, live_children
from .naming import check_name
from .project import Project
from .resolve import (
    MISSING,
    AnalysisFile,
    format_config_value,
    get_path,
    parse_analysis,
    pointer,
    read_analysis,
    resolve,
)
from .txn import Transaction


def _leaves(data, path=()):
    """(path, value) for every leaf; lists and scalars are leaves, empty maps are skipped."""
    if isinstance(data, dict):
        for key, value in data.items():
            yield from _leaves(value, path + (key,))
    elif path:
        yield path, data


def _set_path(data: dict, path: tuple, value) -> None:
    current_mapping = data
    for key in path[:-1]:
        if not isinstance(current_mapping.get(key), dict):
            current_mapping[key] = {}
        current_mapping = current_mapping[key]
    current_mapping[path[-1]] = copy.deepcopy(value)


def _leaf_map(config: dict) -> dict:
    return {path: value for path, value in _leaves(config)}


@dataclass
class KeyMove:
    path: tuple
    base: object
    parent: object  # the parent's current effective value
    child: object

    @property
    def pointer(self) -> str:
        return pointer(self.path)


@dataclass
class Impact:
    name: str
    keys: list[tuple[str, object, object]] = field(default_factory=list)  # pointer, before, after
    rules: list[tuple[str, str, str]] = field(default_factory=list)  # rule, newest before, after
    problems: list[str] = field(default_factory=list)  # new override problems after promotion
    scripts: list[tuple[str, str, str]] = field(default_factory=list)  # rule, script before, after

    @property
    def changed(self) -> bool:
        return bool(self.keys or self.rules or self.problems or self.scripts)


@dataclass
class Plan:
    child: str
    parent: str
    derived_date: str | None
    moves: list[KeyMove] = field(default_factory=list)
    kept: list[KeyMove] = field(default_factory=list)  # child's value equals the baseline
    conflicts: list[KeyMove] = field(default_factory=list)
    renames: dict[str, str] = field(default_factory=dict)
    script_moves: dict[str, tuple[str, str]] = field(default_factory=dict)  # root -> (src_rel, dst_rel)
    blocked: list[str] = field(default_factory=list)
    parent_impact: Impact | None = None
    impacts: list[Impact] = field(default_factory=list)
    writes: dict = field(default_factory=dict)  # Path -> text
    stats: dict = field(default_factory=dict)  # Path -> {"mode", "mtime_ns"} of copied scripts
    clean_extra: list = field(default_factory=list)  # further files the plan read (shared scripts)
    child_event: dict = field(default_factory=dict)
    affected: list[str] = field(default_factory=list)  # analyses whose chain includes the parent

    @property
    def descendant_problems(self) -> list[Impact]:
        return [impact for impact in self.impacts if impact.problems]


# --- planning -----------------------------------------------------------------------------


def _rename(text: str, renames: dict[str, str]) -> str:
    """Edit rule identifiers at token offsets, leaving literal paths and commands intact."""
    if not renames:
        return text
    lines = text.splitlines(keepends=True)
    edits = []
    statement = []
    opens_block = in_block = False  # the indented body of 'ruleorder:' or 'localrules:'
    try:
        for token in tokenize.generate_tokens(io.StringIO(text).readline):
            if token.type == tokenize.NEWLINE:
                opens_block = statement in (["ruleorder", ":"], ["localrules", ":"])
                statement.clear()
                continue
            if token.type == tokenize.INDENT:
                in_block, opens_block = opens_block, False
                continue
            if token.type == tokenize.DEDENT:
                in_block = False
                continue
            if token.type in (tokenize.COMMENT, tokenize.NL):
                continue
            opens_block = False
            if token.type == tokenize.NAME and token.string in renames:
                if (in_block or statement in (["rule"], ["checkpoint"], ["use", "rule"])
                        or (statement[:2] == ["use", "rule"] and statement[-1] == "as")
                        or statement[-2:] in (["rules", "."], ["checkpoints", "."])
                        or statement[:2] in (["ruleorder", ":"], ["localrules", ":"])):
                    row, column = token.start
                    edits.append((row - 1, column, token.end[1], renames[token.string]))
            statement.append(token.string)
    except (tokenize.TokenError, SyntaxError) as e:
        raise SnakemoltError(f"Cannot safely rename the promoted rules: {e}") from None
    for row, start, end, new in reversed(edits):
        lines[row] = lines[row][:start] + new + lines[row][end:]
    return "".join(lines)


def _name_clashes(project: Project, analysis: str, redefined: dict[str, str], changed: str) -> list[str]:
    return [
        f"{project.rel(project.rules_file(analysis))} defines {name!r} differently than {file}: {changed} could "
        "use the wrong one. Rename it in one file or make both definitions equal, commit, then promote."
        for name, file in redefined.items()
    ]


def _script_changes(before: dict, after: dict) -> list[tuple[str, str, str]]:
    show = lambda script: f"{script['owner']}:{(script.get('sha256') or '?')[:12]}" if script else "(none)"  # noqa: E731
    return [(root, show(before.get(root)), show(after.get(root)))
            for root in sorted(set(before) | set(after)) if before.get(root) != after.get(root)]


def _compute_promotion_impact(name: str, before_config: dict, after_config: dict, before_plan, after_plan) -> Impact:
    impact = Impact(name)
    before_leaves, after_leaves = _leaf_map(before_config), _leaf_map(after_config)
    for path in sorted(
        set(before_leaves) | set(after_leaves), key=lambda key_path: [str(segment) for segment in key_path]
    ):
        before_value, after_value = before_leaves.get(path, MISSING), after_leaves.get(path, MISSING)
        if not yamlio.values_equal(before_value, after_value):
            impact.keys.append((pointer(path), before_value, after_value))
    for root in sorted(set(before_plan.versions) | set(after_plan.versions)):
        before_rule, after_rule = before_plan.newest(root), after_plan.newest(root)
        if before_rule != after_rule:
            impact.rules.append((root, before_rule, after_rule))
    impact.problems = [problem for problem in after_plan.problems if problem not in before_plan.problems]
    added = {rule_name for rule_name, _, _ in after_plan.new_rules} - {
        rule_name for rule_name, _, _ in before_plan.new_rules
    }
    impact.rules.extend((rule_name, "absent", rule_name) for rule_name in sorted(added))
    return impact


def make_plan(project: Project, child: str, accept_conflicts: bool = False) -> Plan:
    check_name(child)
    child_file = read_analysis(project, child)
    if child_file.frozen:
        raise SnakemoltError(f"{child} is frozen; only live analyses can be promoted.")
    if child_file.parent is None:
        raise SnakemoltError(
            f"{child} has no parent. Promoting into config/defaults.yaml is not supported: "
            "edit the defaults directly."
        )
    parent = child_file.parent
    parent_file = read_analysis(project, parent)
    if parent_file.frozen:
        raise SnakemoltError(
            f"{child}'s parent {parent} is frozen; promoting into a frozen analysis is not supported."
        )
    child_lineage = lineage.load(project, child) or {}
    derived = child_lineage.get("derived") or {}
    if derived.get("parent") != parent or not isinstance((derived.get("baseline") or {}).get("config"), dict):
        raise SnakemoltError(
            f"{project.rel(project.lineage_file(child))} has no derivation baseline from {parent}, so "
            f"changes cannot be told apart from {parent}'s own. Promote works on analyses made with "
            "'snakemolt derive'."
        )
    plan = Plan(child, parent, derived.get("date"))
    baselines = BaselineResolver(project, child, parent)
    baseline_config = derived["baseline"]["config"]

    resolved_child = resolve(project, child)
    resolved_parent = resolve(project, parent)
    child_plan = overrides.plan(project, resolved_child)
    if child_plan.problems:
        plan.blocked += [f"{child}'s rule overrides: {problem}" for problem in child_plan.problems]
    parent_plan = overrides.plan(project, resolved_parent)

    # configuration: three-way per leaf the child sets
    for path, value in _leaves(child_file.data):
        transferred, _label = baselines.last_transfer("config", pointer(path))
        base = transferred["value"] if transferred else get_path(baseline_config, path, MISSING)
        now = get_path(resolved_parent.config, path, MISSING)
        key_move = KeyMove(path, base, now, value)
        if yamlio.values_equal(value, now):
            continue
        if yamlio.values_equal(now, base):
            plan.moves.append(key_move)
        elif yamlio.values_equal(value, base):
            plan.kept.append(key_move)
        else:
            plan.conflicts.append(key_move)

    # rules: the child's own versions and new rules, renamed to the parent's suffix
    owned_versions = [
        version
        for versions in child_plan.versions.values()
        for version in versions
        if version.analysis == child
    ]
    owned_rules = [rule_name for rule_name, owner, _ in child_plan.new_rules if owner == child]
    parent_versions = {
        version.name: version
        for versions in parent_plan.versions.values()
        for version in versions
        if version.analysis == parent
    }
    for version in owned_versions:
        if version.extends in parent_versions:
            parent_version = parent_versions[version.extends]
            plan.blocked.append(
                f"{version.name!r} ({project.rel(version.file)}:{version.line}) extends {parent}'s {parent_version.name!r} "
                f"({project.rel(parent_version.file)}:{parent_version.line}). Version 1 cannot merge two 'with:' blocks: copy "
                f"{child}'s changes into {parent_version.name!r} by hand, delete {version.name!r}, commit, then promote."
            )
    defined = {version.name for versions in parent_plan.versions.values() for version in versions} | {
        rule_name for rule_name, _, _ in parent_plan.new_rules
    }
    from .lifecycle import known_rules

    taken = defined | known_rules(project)
    for name in [version.name for version in owned_versions] + owned_rules:
        if not name.endswith(f"_{child}"):
            continue  # reported by the override checks
        new = name[: -len(child)] + parent
        if new in taken:
            plan.blocked.append(f"Renaming {name!r} to {new!r} would clash with an existing rule {new!r}.")
        plan.renames[name] = new

    # the parent's new files
    parent_raw_config = yamlio.load(project.analysis_file(parent))
    taken_moves = plan.moves + (plan.conflicts if accept_conflicts else [])
    for key_move in taken_moves:
        _set_path(parent_raw_config, key_move.path, key_move.child)
    parent_config_path = project.analysis_file(parent)
    if taken_moves:
        plan.writes[parent_config_path] = yamlio.render_preserving(parent_config_path.read_text(), parent_raw_config)
    child_rules_path = project.rules_file(child)
    parent_rules_path = project.rules_file(parent)
    texts: dict[Path, str] = {}
    if child_rules_path.is_file():
        _, body = overrides._split_header(child_rules_path.read_text())
        if body.strip():
            old = (
                parent_rules_path.read_text()
                if parent_rules_path.is_file()
                else f"#: @module: Rule overrides of analysis {parent}.\n"
            )
            if not old.endswith("\n"):
                old += "\n"
            moved = _rename(body.strip("\n"), plan.renames)
            try:
                redefined = overrides.redefined_names(project, resolved_child, {child_rules_path: moved})
            except SnakemoltError as e:
                plan.blocked.append(str(e))
            else:
                plan.blocked += _name_clashes(project, child, redefined, f"{parent}'s other rules")
            plan.writes[parent_rules_path] = (
                f"{old}\n# Promoted from {child} on {lineage.today()[:10]}:\n{moved}\n"
            )
            texts[parent_rules_path] = plan.writes[parent_rules_path]

    # managed private scripts owned by the child
    child_manifest: dict[str, scripts.Binding] = {}
    parent_manifest: dict[str, scripts.Binding] = {}
    parent_bindings: dict[str, scripts.Binding] = {}
    try:
        child_manifest = scripts.load_manifest(project, child)
        parent_manifest = scripts.load_manifest(project, parent)
        parent_bindings = scripts.resolve_bindings(project, resolved_parent)
        child_bindings = scripts.resolve_bindings(project, resolved_child)
        plan.blocked += [
            f"{child}'s private scripts: {problem}"
            for problem in scripts.check_supersedes_compat(child_plan, child_bindings, resolved_child)
        ]
    except SnakemoltError as e:
        plan.blocked.append(f"Private script error: {e}")

    parent_entries = {
        rule_name: scripts.binding_to_entry(binding) for rule_name, binding in parent_manifest.items()
    }
    parent_manifest_changed = False
    for root, child_binding in sorted(child_manifest.items()):
        try:
            child_script_bytes = scripts.read_binding_bytes(project, child_binding)
            child_sha = scripts.sha256_bytes(child_script_bytes)
            child_file_stat = scripts.file_stat(child_binding.abs_path)
        except (SnakemoltError, OSError) as e:
            plan.blocked.append(str(e))
            continue
        new_root = plan.renames.get(root, root)
        if new_root != root:
            # The child's added rule moves under the parent's name: its binding follows it. The
            # parent never had this rule, so it has no script of its own to protect.
            if new_root in parent_bindings:
                plan.blocked.append(
                    f"Cannot move {child}'s private script for added rule {root!r}: {parent} already "
                    f"has a script binding for {new_root!r}."
                )
                continue
            file_name = Path(child_binding.rel_path).name
            destination_path = project.scripts_dir(parent) / f"{new_root}/{file_name}"
            if os.path.lexists(destination_path):
                plan.blocked.append(
                    f"Cannot copy private script for {new_root!r}: {project.rel(destination_path)} already exists."
                )
                continue
            plan.writes[destination_path] = child_script_bytes
            plan.stats[destination_path] = child_file_stat
            parent_entries[new_root] = {
                "path": f"{new_root}/{file_name}",
                "source_owner": child,
                "source_path": project.rel(child_binding.abs_path),
                "base_sha256": child_sha,
            }
            parent_manifest_changed = True
            plan.script_moves[new_root] = (project.rel(child_binding.abs_path), project.rel(destination_path))
            continue
        if root in parent_bindings:
            parent_sha = parent_bindings[root].sha256
        else:
            try:
                shared_script_path = scripts.resolve_shared_script(project, root, override_plan=parent_plan)
                parent_sha = scripts.sha256_bytes(shared_script_path.read_bytes())
                plan.clean_extra.append(shared_script_path)
            except SnakemoltError as e:
                plan.blocked.append(f"Private script for {root!r}: {e}")
                continue
        if parent_sha == child_sha:
            continue
        if root in parent_manifest:
            plan.blocked.append(
                f"Both {parent} and {child} define private scripts for {root!r}. "
                f"Merge them by hand into {project.rel(parent_manifest[root].abs_path)}, copy the result over "
                f"{project.rel(child_binding.abs_path)}, commit, then promote."
            )
            continue
        # Verify parent's script baseline before overwriting.
        baseline_state, _baseline_source, baseline_error = baselines.script_baseline(root)
        baseline_sha = (baseline_state or {}).get("sha256")
        if baseline_sha is None:
            plan.blocked.append(
                f"Private script for {root!r} has no verified derivation baseline for {parent} "
                f"({baseline_error or 'no script identity recorded'}); cannot safely move during full promotion."
            )
            continue
        if parent_sha != baseline_sha:
            plan.blocked.append(
                f"Private script for {root!r}: {parent}'s effective script changed since {child} was derived "
                f"(baseline {baseline_sha[:12]}, {parent} now {parent_sha[:12]}, {child} {child_sha[:12]})."
            )
            continue
        file_name = Path(child_binding.rel_path).name
        script_relative_path = f"{root}/{file_name}"
        destination_path = project.scripts_dir(parent) / script_relative_path
        if os.path.lexists(destination_path):
            plan.blocked.append(
                f"Cannot copy private script for {root!r}: {project.rel(destination_path)} already exists."
            )
            continue
        plan.writes[destination_path] = child_script_bytes
        plan.stats[destination_path] = child_file_stat
        parent_entries[root] = {
            "path": script_relative_path,
            "source_owner": child,
            "source_path": project.rel(child_binding.abs_path),
            "base_sha256": child_sha,
            **({"base_rule": child_binding.base_rule} if child_binding.base_rule else {}),
        }
        parent_manifest_changed = True
        plan.script_moves[root] = (project.rel(child_binding.abs_path), project.rel(destination_path))
    if parent_manifest_changed:
        plan.writes[project.scripts_manifest(parent)] = scripts.dump_manifest(parent, parent_entries)

    if not (plan.moves or plan.conflicts or parent_rules_path in texts or plan.script_moves):
        plan.blocked.append(
            f"Nothing to promote: {parent} already has every value {child} sets"
            + (f" (or kept its own, see above)" if plan.kept else "")
            + f" and {child} has no rule overrides or private script changes. "
              f"To keep {child} as it is, use 'snakemolt freeze {child}'."
        )

    # the child's freeze, from its pre-promotion state
    if not child_plan.problems:
        try:
            freeze_plan = freeze_changes(project, child, resolved_child, child_plan, child_file)
        except SnakemoltError as e:
            plan.blocked.append(str(e))
        else:
            plan.writes.update(freeze_plan.writes)
            plan.stats.update(freeze_plan.stats)
            plan.child_event = freeze_plan.event
            texts.update(
                {
                    rules_path: rule_text
                    for rules_path, rule_text in freeze_plan.writes.items()
                    if rules_path.suffix == ".smk"
                }
            )

    # simulate: the parent with its new file, the child frozen
    new_parent = parse_analysis(parent, parent_raw_config)
    frozen_child = AnalysisFile(child, copy.deepcopy(resolved_child.config), frozen=True, frozen_from=parent)

    def loader(loader_project, name):
        if name == parent:
            return new_parent
        if name == child:
            return frozen_child
        return read_analysis(loader_project, name)

    parent_after = resolve(project, parent, loader=loader)
    parent_plan_after = overrides.plan(project, parent_after, texts)
    plan.parent_impact = _compute_promotion_impact(
        parent, resolved_parent.config, parent_after.config, parent_plan, parent_plan_after
    )
    script_overlay = {
        script_path: content
        for script_path, content in plan.writes.items()
        if project.analysis_scripts_dir in script_path.parents
    }
    catalog = None
    try:
        catalog, _ambiguous = scripts.shared_rules_catalog(project)
        plan.parent_impact.scripts = _script_changes(
            scripts.effective_summary(project, resolved_parent, parent_plan, catalog=catalog),
            scripts.effective_summary(
                project, parent_after, parent_plan_after, overlay=script_overlay, catalog=catalog
            ),
        )
    except SnakemoltError as e:
        plan.blocked.append(f"{parent}'s private scripts after promotion: {e}")
    if script_overlay:
        try:
            parent_bindings_after = scripts.resolve_bindings(project, parent_after, overlay=script_overlay)
            plan.blocked += [
                f"{parent}'s private scripts: {problem}"
                for problem in scripts.check_supersedes_compat(
                    parent_plan_after, parent_bindings_after, parent_after
                )
            ]
        except SnakemoltError as e:
            plan.blocked.append(f"{parent}'s private scripts after promotion: {e}")
    landed = {version.name for versions in parent_plan_after.versions.values() for version in versions} | {
        rule_name for rule_name, _, _ in parent_plan_after.new_rules
    }
    lost = [f"{old_name} -> {new_name}" for old_name, new_name in plan.renames.items() if new_name not in landed]
    plan.blocked += [
        f"{parent}'s rule file after promotion: {problem}"
        for problem in parent_plan_after.problems
        if problem not in parent_plan.problems
    ]
    if lost:
        plan.blocked.append(
            f"These rules would not reach {parent}'s rule file: {', '.join(lost)}. "
            f"Check how {project.rel(child_rules_path)} is laid out (its '#: @module:' block, then the rules)."
        )
    defaults = yamlio.load(project.defaults_file) if project.defaults_file.is_file() else {}
    composed = None
    try:
        composed = schema.compose(project)
        validation_problems = schema.problems(parent_after.config, composed, defaults)
        if validation_problems:
            plan.blocked.append(f"{parent}'s configuration would not validate: " + "; ".join(validation_problems))
        child_bad = schema.problems(resolved_child.config, composed, defaults)
        if child_bad:
            plan.blocked.append(f"{child}'s configuration does not validate: " + "; ".join(child_bad))
    except SnakemoltError as e:
        plan.blocked.append(str(e))

    for name in project.analyses():
        if name in (child, parent):
            continue
        try:
            before = resolve(project, name)
        except SnakemoltError:
            continue
        if parent not in before.chain and child not in before.chain:
            continue
        if parent in before.chain:
            plan.affected.append(name)
        after = resolve(project, name, loader=loader)
        after_plan = overrides.plan(project, after, texts)
        before_plan = overrides.plan(project, before)
        impact = _compute_promotion_impact(name, before.config, after.config, before_plan, after_plan)
        try:
            known = overrides.redefined_names(project, before)
            redefined = overrides.redefined_names(project, after, texts)
        except SnakemoltError:
            pass  # an unreadable rule file of another analysis: 'check' reports it
        else:
            new = {redefined_name: project.rel(child_rules_path) for redefined_name in redefined
                   if redefined_name not in known}
            plan.blocked += _name_clashes(project, name, new, f"the rules promoted from {child}, in {name},")
        if catalog is not None:
            try:
                impact.scripts = _script_changes(
                    scripts.effective_summary(project, before, before_plan, catalog=catalog),
                    scripts.effective_summary(
                        project, after, after_plan, overlay=script_overlay, catalog=catalog
                    ),
                )
            except SnakemoltError as e:
                plan.blocked.append(f"{name}'s private scripts after promotion: {e}")
        if script_overlay:
            try:
                after_bindings = scripts.resolve_bindings(project, after, overlay=script_overlay)
                impact.problems += scripts.check_supersedes_compat(after_plan, after_bindings, after)
            except SnakemoltError as e:
                plan.blocked.append(f"{name}'s private scripts after promotion: {e}")
        if composed is not None:
            try:
                before_bad = set(schema.problems(before.config, composed, defaults))
                after_bad = [
                    problem
                    for problem in schema.problems(after.config, composed, defaults)
                    if problem not in before_bad
                ]
            except SnakemoltError as e:
                plan.blocked.append(str(e))
                after_bad = []
            if after_bad:
                plan.blocked.append(f"{name}'s configuration would not validate: " + "; ".join(after_bad))
        if impact.changed:
            plan.impacts.append(impact)
    return plan


# --- rendering ----------------------------------------------------------------------------


def render(project: Project, plan: Plan, accept_conflicts: bool) -> str:
    parent, child = plan.parent, plan.child
    since = f" (derived {plan.derived_date[:10]})" if plan.derived_date else ""
    lines = [f"Promote {child} into {parent}{since}:"]
    parent_impact = plan.parent_impact
    if parent_impact and (parent_impact.keys or parent_impact.rules or parent_impact.scripts):
        lines.append(f"  {parent} changes:")
        lines += [
            f"    {config_pointer}: {format_config_value(before)} -> {format_config_value(after)}"
            for config_pointer, before, after in parent_impact.keys
        ]
        lines += [f"    rule {root}: uses {after} (was {before})" for root, before, after in parent_impact.rules]
        lines += [f"    script {root}: {after} (was {before})" for root, before, after in parent_impact.scripts]
    else:
        lines.append(f"  {parent}'s effective configuration, rules and scripts do not change.")
    if plan.renames:
        lines.append(
            "  Rules renamed as they move: "
            + ", ".join(f"{old_name} -> {new_name}" for old_name, new_name in plan.renames.items())
        )
    if plan.script_moves:
        lines.append("  Private scripts copied:")
        lines += [f"    {root}: {src} -> {dst}" for root, (src, dst) in sorted(plan.script_moves.items())]
    if plan.kept:
        lines.append(
            f"  Not moved ({child}'s value is the one {parent} had when {child} was derived or last promoted it; {parent} changed it since):"
        )
        lines += [
            f"    {key_move.pointer}: {parent} keeps {format_config_value(key_move.parent)} ({child} has "
            f"{format_config_value(key_move.child)})"
            for key_move in plan.kept
        ]
    lines.append(f"  {child} freezes at its current state (frozen_from: {parent}); its outputs are left unchanged.")
    if plan.conflicts:
        verdict = f"{child}'s value is taken" if accept_conflicts else "blocks the promotion"
        lines.append(f"  Conflicts: {parent} also changed these keys since {child} was derived ({verdict}):")
        lines += [
            f"    {key_move.pointer}: baseline {format_config_value(key_move.base)}, {parent} now "
            f"{format_config_value(key_move.parent)}, {child} {format_config_value(key_move.child)}"
            for key_move in plan.conflicts
        ]
    changed = [impact for impact in plan.impacts if impact.keys or impact.rules or impact.scripts]
    if changed:
        lines.append("  Other live analyses that change:")
        for impact in changed:
            parts = [
                f"{config_pointer} {format_config_value(before)} -> {format_config_value(after)}"
                for config_pointer, before, after in impact.keys
            ]
            parts += [f"rule {root} uses {after} (was {before})" for root, before, after in impact.rules]
            parts += [f"script {root} {after} (was {before})" for root, before, after in impact.scripts]
            lines.append(f"    {impact.name}: " + "; ".join(parts))
    if plan.descendant_problems:
        verdict = "they will stop at load until fixed" if accept_conflicts else "blocks the promotion"
        lines.append(f"  Live analyses that would stop on their rule overrides ({verdict}):")
        for impact in plan.descendant_problems:
            lines += [f"    {impact.name}: {problem}" for problem in impact.problems]
    if not changed and not plan.descendant_problems:
        lines.append("  No other live analysis changes.")
    if plan.blocked:
        lines.append("  Cannot promote:")
        lines += [f"    {problem}" for problem in plan.blocked]
    return "\n".join(lines)


# --- the command --------------------------------------------------------------------------


def promote(project: Project, analysis: str, apply: bool = True, accept_conflicts: bool = False) -> Outcome:
    if not apply:
        plan = make_plan(project, analysis, accept_conflicts)
        return Outcome(render(project, plan, accept_conflicts) + "\n\n(preview: nothing was changed)")
    with Transaction(project, f"promote {analysis}") as transaction:  # recovers a crashed operation first
        plan = make_plan(project, analysis, accept_conflicts)
        text = render(project, plan, accept_conflicts)
        if plan.blocked:
            raise SnakemoltError(text)
        if (plan.conflicts or plan.descendant_problems) and not accept_conflicts:
            raise SnakemoltError(
                text + "\n\nResolve these first, or pass --accept-conflicts to go ahead anyway."
            )
        parent, child = plan.parent, plan.child
        resolved_child = resolve(project, child)
        resolved_parent = resolve(project, parent)
        # The affected analyses' files too: an uncommitted edit there could hide a problem that
        # the committed file brings back.
        affected_inputs = [
            input_path
            for analysis_name in plan.affected
            for input_path in files_read_by(project, resolve(project, analysis_name))
        ]
        transaction.require_clean(
            files_read_by(project, resolved_child)
            + scripts.candidate_files(project, resolved_parent)
            + affected_inputs
            + list(plan.clean_extra)
            + [project.lineage_file(child), project.lineage_file(parent)]
            + [
                script_path
                for script_path in plan.writes
                if project.analysis_scripts_dir in script_path.parents
            ],
            reason="the lineage records the commit these files come from",
        )
        transaction.require_not_running([child, parent, *plan.affected])
        for path, content in plan.writes.items():
            transaction.write(path, content, **plan.stats.get(path, {}))
        taken = plan.moves + (plan.conflicts if accept_conflicts else [])
        fields = dict(
            keys=[key_move.pointer for key_move in taken],
            rules=dict(plan.renames),
            accepted_conflicts=[key_move.pointer for key_move in plan.conflicts] if accept_conflicts else [],
            **(
                {"scripts": {rule_name: dst for rule_name, (_source_path, dst) in sorted(plan.script_moves.items())}}
                if plan.script_moves
                else {}
            ),
        )
        child_lineage = lineage.load(project, child) or lineage.empty(child)
        child_lineage.setdefault("events", []).append(
            lineage.event(
                project,
                "promote",
                into=parent,
                **fields,
                **{
                    field_name: field_value
                    for field_name, field_value in plan.child_event.items()
                    if field_name in ("frozen_from", "copied")
                },
            )
        )
        transaction.write(project.lineage_file(child), lineage.dumps(child_lineage))
        parent_lineage = lineage.load(project, parent) or lineage.empty(parent)
        parent_lineage.setdefault("events", []).append(
            lineage.event(project, "promoted_into", **{"from": child}, **fields)
        )
        transaction.write(project.lineage_file(parent), lineage.dumps(parent_lineage))
    link_notes = [
        link_note for linked_analysis in (parent, child) if (link_note := ensure_link(project, linked_analysis))
    ]
    changed = [changed_path for changed_path in plan.writes] + [
        project.lineage_file(child),
        project.lineage_file(parent),
    ]
    notes = [text, *link_notes]
    kids = live_children(project, child)
    if kids:
        notes.append(f"{child}'s live children ({', '.join(kids)}) now start from {child}'s snapshot.")
    rerun = [parent] + [impact.name for impact in plan.impacts if impact.keys or impact.rules or impact.scripts]
    notes.append(
        "To see what reruns: 'snakemake -n' in "
        + ", ".join(f"results/{analysis_name}" for analysis_name in rerun)
        + "."
    )
    return Outcome(
        f"Promoted {child} into {parent}; {child} is now frozen.",
        changed=sorted(set(changed)),
        commit_message=f"Promote {child} into {parent}",
        notes=notes,
    )


__all__ = ["make_plan", "promote", "render"]
