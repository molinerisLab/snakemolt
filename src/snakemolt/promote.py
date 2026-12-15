"""``promote C``: move a live child's changes into its live parent; the child then freezes.

Configuration, a three-way comparison per key the child sets, against the parent's effective
configuration recorded when the child was derived (the baseline):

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
import json
import os
import re
import tokenize
from dataclasses import dataclass, field
from pathlib import Path

from . import lineage, overrides, schema, scripts, yamlio
from .errors import SnakemoltError
from .lifecycle import Outcome, ensure_link, files_read_by, freeze_changes, live_children
from .naming import check_name
from .project import Project
from .resolve import AnalysisFile, get_path, parse_analysis, pointer, read_analysis, resolve
from .txn import Transaction

MISSING = object()


def _leaves(data, path=()):
    """(path, value) for every leaf; lists and scalars are leaves, empty maps are skipped."""
    if isinstance(data, dict):
        for k, v in data.items():
            yield from _leaves(v, path + (k,))
    elif path:
        yield path, data


def _set_path(data: dict, path: tuple, value) -> None:
    cur = data
    for k in path[:-1]:
        if not isinstance(cur.get(k), dict):
            cur[k] = {}
        cur = cur[k]
    cur[path[-1]] = copy.deepcopy(value)


def _show(v) -> str:
    return "(unset)" if v is MISSING else json.dumps(v, default=str)


def _leaf_map(config: dict) -> dict:
    return {path: v for path, v in _leaves(config)}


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
        return [i for i in self.impacts if i.problems]


# --- planning -----------------------------------------------------------------------------


_SUPERSEDES_COMMENT_RE = re.compile(r"^(#:\s*@supersedes\s*:\s*)(\S+)")


def _rename(text: str, renames: dict[str, str], *, rename_supersedes: bool = False) -> str:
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
            if token.type == tokenize.COMMENT:
                if rename_supersedes:
                    m = _SUPERSEDES_COMMENT_RE.match(token.string)
                    if m and m.group(2) in renames:
                        row, col = token.start
                        s = col + m.start(2)
                        e = col + m.end(2)
                        edits.append((row - 1, s, e, renames[m.group(2)]))
                continue
            if token.type == tokenize.NL:
                continue
            opens_block = False
            if token.type == tokenize.NAME and token.string in renames:
                if (in_block or statement in (["rule"], ["checkpoint"], ["use", "rule"])
                        or (statement[:2] == ["use", "rule"] and statement[-1] == "as")
                        or statement[-2:] in (["rules", "."], ["checkpoints", "."])
                        or statement[:2] in (["ruleorder", ":"], ["localrules", ":"])):
                    row, col = token.start
                    edits.append((row - 1, col, token.end[1], renames[token.string]))
            statement.append(token.string)
    except (tokenize.TokenError, SyntaxError) as e:
        raise SnakemoltError(f"Cannot safely rename the promoted rules: {e}") from None
    for row, start, end, new in reversed(edits):
        lines[row] = lines[row][:start] + new + lines[row][end:]
    return "".join(lines)


def _script_changes(before: dict, after: dict) -> list[tuple[str, str, str]]:
    show = lambda s: f"{s['owner']}:{(s.get('sha256') or '?')[:12]}" if s else "(none)"  # noqa: E731
    return [(root, show(before.get(root)), show(after.get(root)))
            for root in sorted(set(before) | set(after)) if before.get(root) != after.get(root)]


def _diff(name: str, before_cfg: dict, after_cfg: dict, before_plan, after_plan) -> Impact:
    imp = Impact(name)
    b, a = _leaf_map(before_cfg), _leaf_map(after_cfg)
    for path in sorted(set(b) | set(a), key=lambda p: [str(x) for x in p]):
        vb, va = b.get(path, MISSING), a.get(path, MISSING)
        if not yamlio.values_equal(vb, va):
            imp.keys.append((pointer(path), vb, va))
    for root in sorted(set(before_plan.versions) | set(after_plan.versions)):
        nb, na = before_plan.newest(root), after_plan.newest(root)
        if nb != na:
            imp.rules.append((root, nb, na))
    imp.problems = [x for x in after_plan.problems if x not in before_plan.problems]
    added = {r for r, _, _ in after_plan.new_rules} - {r for r, _, _ in before_plan.new_rules}
    imp.rules.extend((r, "absent", r) for r in sorted(added))
    return imp


def make_plan(project: Project, child: str, accept_conflicts: bool = False) -> Plan:
    check_name(child)
    own = read_analysis(project, child)
    if own.frozen:
        raise SnakemoltError(f"{child} is frozen; only live analyses can be promoted.")
    if own.parent is None:
        raise SnakemoltError(
            f"{child} has no parent. Promoting into config/defaults.yaml is not supported: "
            "edit the defaults directly."
        )
    parent = own.parent
    pfile = read_analysis(project, parent)
    if pfile.frozen:
        raise SnakemoltError(
            f"{child}'s parent {parent} is frozen; promoting into a frozen analysis is not supported."
        )
    lin = lineage.load(project, child) or {}
    derived = lin.get("derived") or {}
    if derived.get("parent") != parent or not isinstance((derived.get("baseline") or {}).get("config"), dict):
        raise SnakemoltError(
            f"{project.rel(project.lineage_file(child))} has no derivation baseline from {parent}, so "
            f"changes cannot be told apart from {parent}'s own. Promote works on analyses made with "
            "'snakemolt derive'."
        )
    plan = Plan(child, parent, derived.get("date"))
    base_cfg = derived["baseline"]["config"]

    cres = resolve(project, child)
    pres = resolve(project, parent)
    cplan = overrides.plan(project, cres)
    if cplan.problems:
        plan.blocked += [f"{child}'s rule overrides: {x}" for x in cplan.problems]
    pplan = overrides.plan(project, pres)

    # configuration: three-way per leaf the child sets
    for path, value in _leaves(own.data):
        base = get_path(base_cfg, path, MISSING)
        now = get_path(pres.config, path, MISSING)
        mv = KeyMove(path, base, now, value)
        if yamlio.values_equal(value, now):
            continue
        if yamlio.values_equal(now, base):
            plan.moves.append(mv)
        elif yamlio.values_equal(value, base):
            plan.kept.append(mv)
        else:
            plan.conflicts.append(mv)

    # rules: the child's own versions and new rules, renamed to the parent's suffix
    owned_versions = [v for vs in cplan.versions.values() for v in vs if v.analysis == child]
    owned_rules = [r for r, a, _ in cplan.new_rules if a == child]
    parent_versions = {v.name: v for vs in pplan.versions.values() for v in vs if v.analysis == parent}
    for v in owned_versions:
        if v.extends in parent_versions:
            pv = parent_versions[v.extends]
            plan.blocked.append(
                f"{v.name!r} ({project.rel(v.file)}:{v.line}) extends {parent}'s {pv.name!r} "
                f"({project.rel(pv.file)}:{pv.line}). Version 1 cannot merge two 'with:' blocks: copy "
                f"{child}'s changes into {pv.name!r} by hand, delete {v.name!r}, commit, then promote."
            )
    defined = {v.name for vs in pplan.versions.values() for v in vs} | {r for r, _, _ in pplan.new_rules}
    from .lifecycle import known_rules

    taken = defined | known_rules(project)
    for name in [v.name for v in owned_versions] + owned_rules:
        if not name.endswith(f"_{child}"):
            continue  # reported by the override checks
        new = name[: -len(child)] + parent
        if new in taken:
            plan.blocked.append(f"Renaming {name!r} to {new!r} would clash with an existing rule {new!r}.")
        plan.renames[name] = new

    # the parent's new files
    praw = yamlio.load(project.analysis_file(parent))
    taken_moves = plan.moves + (plan.conflicts if accept_conflicts else [])
    for mv in taken_moves:
        _set_path(praw, mv.path, mv.child)
    pcfg_path = project.analysis_file(parent)
    if taken_moves:
        plan.writes[pcfg_path] = yamlio.render_preserving(pcfg_path.read_text(), praw)
    crules = project.rules_file(child)
    prules = project.rules_file(parent)
    texts: dict[Path, str] = {}
    if crules.is_file():
        _, body = overrides._split_header(crules.read_text())
        if body.strip():
            old = prules.read_text() if prules.is_file() else f"#: @module: Rule overrides of analysis {parent}.\n"
            if not old.endswith("\n"):
                old += "\n"
            moved = _rename(body.strip("\n"), plan.renames)
            plan.writes[prules] = (
                f"{old}\n# Promoted from {child} on {lineage.today()[:10]}:\n{moved}\n"
            )
            texts[prules] = plan.writes[prules]

    # managed private scripts owned by the child
    c_own_scripts: dict[str, scripts.Binding] = {}
    p_own_scripts: dict[str, scripts.Binding] = {}
    p_eff_scripts: dict[str, scripts.Binding] = {}
    try:
        c_own_scripts = scripts.load_manifest(project, child)
        p_own_scripts = scripts.load_manifest(project, parent)
        p_eff_scripts = scripts.resolve_bindings(project, pres)
        c_eff_scripts = scripts.resolve_bindings(project, cres)
        plan.blocked += [f"{child}'s private scripts: {x}" for x in scripts.check_supersedes_compat(cplan, c_eff_scripts, cres)]
    except SnakemoltError as e:
        plan.blocked.append(f"Private script error: {e}")

    from .selective import _BaselineResolver  # imported here: selective imports this module

    # Git at the derivation commit first (also for lineage written before stored evidence).
    baselines = _BaselineResolver(project, child, parent, [parent, child], lin, lineage.load(project, parent) or {})
    p_manifest_entries = {r: scripts.binding_to_entry(b) for r, b in p_own_scripts.items()}
    p_manifest_dirty = False
    for root, cb in sorted(c_own_scripts.items()):
        try:
            c_data = scripts.read_binding_bytes(project, cb)
            c_sha = scripts.sha256_bytes(c_data)
            c_stat = scripts.file_stat(cb.abs_path)
        except (SnakemoltError, OSError) as e:
            plan.blocked.append(str(e))
            continue
        new_root = plan.renames.get(root, root)
        if new_root != root:
            # The child's added rule moves under the parent's name: its binding follows it. The
            # parent never had this rule, so it has no script of its own to protect.
            if new_root in p_eff_scripts:
                plan.blocked.append(
                    f"Cannot move {child}'s private script for added rule {root!r}: {parent} already "
                    f"has a script binding for {new_root!r}."
                )
                continue
            fname = Path(cb.rel_path).name
            dst = project.scripts_dir(parent) / f"{new_root}/{fname}"
            if os.path.lexists(dst):
                plan.blocked.append(f"Cannot copy private script for {new_root!r}: {project.rel(dst)} already exists.")
                continue
            plan.writes[dst] = c_data
            plan.stats[dst] = c_stat
            p_manifest_entries[new_root] = {
                "path": f"{new_root}/{fname}",
                "source_owner": child,
                "source_path": project.rel(cb.abs_path),
                "base_sha256": c_sha,
            }
            p_manifest_dirty = True
            plan.script_moves[new_root] = (project.rel(cb.abs_path), project.rel(dst))
            continue
        if root in p_eff_scripts:
            p_sha = p_eff_scripts[root].sha256
        else:
            try:
                sp = scripts.resolve_shared_script(project, root, override_plan=pplan)
                p_sha = scripts.sha256_bytes(sp.read_bytes())
                plan.clean_extra.append(sp)
            except SnakemoltError as e:
                plan.blocked.append(f"Private script for {root!r}: {e}")
                continue
        if p_sha == c_sha:
            continue
        if root in p_own_scripts:
            plan.blocked.append(
                f"Both {parent} and {child} define private scripts for {root!r}. "
                f"Full promotion cannot merge them automatically; use "
                f"'snakemolt promote {child} --script {root}' or reconcile by hand."
            )
            continue
        # Verify parent's script baseline before overwriting.
        bstate, _bsrc, berr = baselines.script_baseline(root)
        b_sha = (bstate or {}).get("sha256")
        if b_sha is None:
            plan.blocked.append(
                f"Private script for {root!r} has no verified derivation baseline for {parent} "
                f"({berr or 'no script identity recorded'}); cannot safely move during full promotion."
            )
            continue
        if p_sha != b_sha:
            plan.blocked.append(
                f"Private script for {root!r}: {parent}'s effective script changed since {child} was derived "
                f"(baseline {b_sha[:12]}, {parent} now {p_sha[:12]}, {child} {c_sha[:12]})."
            )
            continue
        fname = Path(cb.rel_path).name
        rel_in_dir = f"{root}/{fname}"
        dst = project.scripts_dir(parent) / rel_in_dir
        if os.path.lexists(dst):
            plan.blocked.append(f"Cannot copy private script for {root!r}: {project.rel(dst)} already exists.")
            continue
        plan.writes[dst] = c_data
        plan.stats[dst] = c_stat
        p_manifest_entries[root] = {
            "path": rel_in_dir,
            "source_owner": child,
            "source_path": project.rel(cb.abs_path),
            "base_sha256": c_sha,
            **({"base_rule": cb.base_rule} if cb.base_rule else {}),
        }
        p_manifest_dirty = True
        plan.script_moves[root] = (project.rel(cb.abs_path), project.rel(dst))
    if p_manifest_dirty:
        plan.writes[project.scripts_manifest(parent)] = scripts.dump_manifest(parent, p_manifest_entries)

    if not (plan.moves or plan.conflicts or prules in texts or plan.script_moves):
        plan.blocked.append(
            f"Nothing to promote: {parent} already has every value {child} sets"
            + (f" (or kept its own, see above)" if plan.kept else "")
            + f" and {child} has no rule overrides or private script changes. "
              f"To keep {child} as it is, use 'snakemolt freeze {child}'."
        )

    # the child's freeze, from its pre-promotion state
    if not cplan.problems:
        try:
            fc = freeze_changes(project, child, cres, cplan, own)
        except SnakemoltError as e:
            plan.blocked.append(str(e))
        else:
            plan.writes.update(fc.writes)
            plan.stats.update(fc.stats)
            plan.child_event = fc.event
            texts.update({p: t for p, t in fc.writes.items() if p.suffix == ".smk"})

    # simulate: the parent with its new file, the child frozen
    new_parent = parse_analysis(parent, praw)
    frozen_child = AnalysisFile(child, copy.deepcopy(cres.config), frozen=True, frozen_from=parent)

    def loader(proj, name):
        if name == parent:
            return new_parent
        if name == child:
            return frozen_child
        return read_analysis(proj, name)

    after_p = resolve(project, parent, loader=loader)
    after_pplan = overrides.plan(project, after_p, texts)
    plan.parent_impact = _diff(parent, pres.config, after_p.config, pplan, after_pplan)
    script_overlay = {p: v for p, v in plan.writes.items() if project.analysis_scripts_dir in p.parents}
    catalog = None
    try:
        catalog, _amb = scripts.shared_rules_catalog(project)
        plan.parent_impact.scripts = _script_changes(
            scripts.effective_summary(project, pres, pplan, catalog=catalog),
            scripts.effective_summary(project, after_p, after_pplan, overlay=script_overlay, catalog=catalog),
        )
    except SnakemoltError as e:
        plan.blocked.append(f"{parent}'s private scripts after promotion: {e}")
    if script_overlay:
        try:
            after_pb = scripts.resolve_bindings(project, after_p, overlay=script_overlay)
            plan.blocked += [f"{parent}'s private scripts: {x}"
                             for x in scripts.check_supersedes_compat(after_pplan, after_pb, after_p)]
        except SnakemoltError as e:
            plan.blocked.append(f"{parent}'s private scripts after promotion: {e}")
    landed = {v.name for vs in after_pplan.versions.values() for v in vs} | {r for r, _, _ in after_pplan.new_rules}
    lost = [f"{a} -> {b}" for a, b in plan.renames.items() if b not in landed]
    plan.blocked += [f"{parent}'s rule file after promotion: {x}" for x in after_pplan.problems
                     if x not in pplan.problems]
    if lost:
        plan.blocked.append(
            f"These rules would not reach {parent}'s rule file: {', '.join(lost)}. "
            f"Check how {project.rel(crules)} is laid out (its '#: @module:' block, then the rules)."
        )
    defaults = yamlio.load(project.defaults_file) if project.defaults_file.is_file() else {}
    composed = None
    try:
        composed = schema.compose(project)
        bad = schema.problems(after_p.config, composed, defaults)
        if bad:
            plan.blocked.append(f"{parent}'s configuration would not validate: " + "; ".join(bad))
        child_bad = schema.problems(cres.config, composed, defaults)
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
        imp = _diff(name, before.config, after.config, before_plan, after_plan)
        if catalog is not None:
            try:
                imp.scripts = _script_changes(
                    scripts.effective_summary(project, before, before_plan, catalog=catalog),
                    scripts.effective_summary(project, after, after_plan, overlay=script_overlay, catalog=catalog),
                )
            except SnakemoltError as e:
                plan.blocked.append(f"{name}'s private scripts after promotion: {e}")
        if script_overlay:
            try:
                ab = scripts.resolve_bindings(project, after, overlay=script_overlay)
                imp.problems += scripts.check_supersedes_compat(after_plan, ab, after)
            except SnakemoltError as e:
                plan.blocked.append(f"{name}'s private scripts after promotion: {e}")
        if composed is not None:
            try:
                before_bad = set(schema.problems(before.config, composed, defaults))
                after_bad = [x for x in schema.problems(after.config, composed, defaults) if x not in before_bad]
            except SnakemoltError as e:
                plan.blocked.append(str(e))
                after_bad = []
            if after_bad:
                plan.blocked.append(f"{name}'s configuration would not validate: " + "; ".join(after_bad))
        if imp.changed:
            plan.impacts.append(imp)
    return plan


# --- rendering ----------------------------------------------------------------------------


def render(project: Project, plan: Plan, accept_conflicts: bool) -> str:
    P, C = plan.parent, plan.child
    since = f" (derived {plan.derived_date[:10]})" if plan.derived_date else ""
    out = [f"Promote {C} into {P}{since}:"]
    pi = plan.parent_impact
    if pi and (pi.keys or pi.rules or pi.scripts):
        out.append(f"  {P} changes:")
        out += [f"    {ptr}: {_show(b)} -> {_show(a)}" for ptr, b, a in pi.keys]
        out += [f"    rule {root}: uses {a} (was {b})" for root, b, a in pi.rules]
        out += [f"    script {root}: {a} (was {b})" for root, b, a in pi.scripts]
    else:
        out.append(f"  {P}'s effective configuration, rules and scripts do not change.")
    if plan.renames:
        out.append("  Rules renamed as they move: " + ", ".join(f"{a} -> {b}" for a, b in plan.renames.items()))
    if plan.script_moves:
        out.append("  Private scripts copied:")
        out += [f"    {root}: {src} -> {dst}" for root, (src, dst) in sorted(plan.script_moves.items())]
    if plan.kept:
        out.append(f"  Not moved ({C}'s value is the one {P} had when {C} was derived; {P} changed it since):")
        out += [f"    {m.pointer}: {P} keeps {_show(m.parent)} ({C} has {_show(m.child)})" for m in plan.kept]
    out.append(f"  {C} freezes at its current state (frozen_from: {P}); its outputs are left unchanged.")
    if plan.conflicts:
        verdict = f"{C}'s value is taken" if accept_conflicts else "blocks the promotion"
        out.append(f"  Conflicts: {P} also changed these keys since {C} was derived ({verdict}):")
        out += [f"    {m.pointer}: baseline {_show(m.base)}, {P} now {_show(m.parent)}, {C} {_show(m.child)}"
                for m in plan.conflicts]
    changed = [i for i in plan.impacts if i.keys or i.rules or i.scripts]
    if changed:
        out.append("  Other live analyses that change:")
        for i in changed:
            parts = [f"{ptr} {_show(b)} -> {_show(a)}" for ptr, b, a in i.keys]
            parts += [f"rule {root} uses {a} (was {b})" for root, b, a in i.rules]
            parts += [f"script {root} {a} (was {b})" for root, b, a in i.scripts]
            out.append(f"    {i.name}: " + "; ".join(parts))
    if plan.descendant_problems:
        verdict = "they will stop at load until fixed" if accept_conflicts else "blocks the promotion"
        out.append(f"  Live analyses that would stop on their rule overrides ({verdict}):")
        for i in plan.descendant_problems:
            out += [f"    {i.name}: {x}" for x in i.problems]
    if not changed and not plan.descendant_problems:
        out.append("  No other live analysis changes.")
    if plan.blocked:
        out.append("  Cannot promote:")
        out += [f"    {x}" for x in plan.blocked]
    return "\n".join(out)


# --- the command --------------------------------------------------------------------------


def promote(project: Project, analysis: str, apply: bool = True, accept_conflicts: bool = False) -> Outcome:
    if not apply:
        plan = make_plan(project, analysis, accept_conflicts)
        return Outcome(render(project, plan, accept_conflicts) + "\n\n(preview: nothing was changed)")
    with Transaction(project, f"promote {analysis}") as tx:  # recovers a crashed operation first
        plan = make_plan(project, analysis, accept_conflicts)
        text = render(project, plan, accept_conflicts)
        if plan.blocked:
            raise SnakemoltError(text)
        if (plan.conflicts or plan.descendant_problems) and not accept_conflicts:
            raise SnakemoltError(
                text + "\n\nResolve these first, or pass --accept-conflicts to go ahead anyway."
            )
        P, C = plan.parent, plan.child
        cres = resolve(project, C)
        pres = resolve(project, P)
        # The affected analyses' files too: an uncommitted edit there could hide a problem that
        # the committed file brings back.
        affected_inputs = [f for n in plan.affected for f in files_read_by(project, resolve(project, n))]
        tx.require_clean(
            files_read_by(project, cres)
            + scripts.candidate_files(project, pres)
            + affected_inputs
            + list(plan.clean_extra)
            + [project.lineage_file(C), project.lineage_file(P)]
            + [p for p in plan.writes if project.analysis_scripts_dir in p.parents],
            why="the lineage records the commit these files come from",
        )
        tx.require_not_running([C, P, *plan.affected])
        for path, t in plan.writes.items():
            tx.write(path, t, **plan.stats.get(path, {}))
        taken = plan.moves + (plan.conflicts if accept_conflicts else [])
        fields = dict(keys=[m.pointer for m in taken], rules=dict(plan.renames),
                      accepted_conflicts=[m.pointer for m in plan.conflicts] if accept_conflicts else [],
                      **({"scripts": {r: dst for r, (_s, dst) in sorted(plan.script_moves.items())}}
                         if plan.script_moves else {}))
        cl = lineage.load(project, C) or lineage.empty(C)
        cl.setdefault("events", []).append(lineage.event(project, "promote", into=P, **fields, **{
            k: v for k, v in plan.child_event.items() if k in ("frozen_from", "copied")}))
        tx.write(project.lineage_file(C), lineage.dumps(cl))
        pl = lineage.load(project, P) or lineage.empty(P)
        pl.setdefault("events", []).append(lineage.event(project, "promoted_into", **{"from": C}, **fields))
        tx.write(project.lineage_file(P), lineage.dumps(pl))
    link_notes = [n for who in (P, C) if (n := ensure_link(project, who))]
    changed = [p for p in plan.writes] + [project.lineage_file(C), project.lineage_file(P)]
    notes = [text, *link_notes]
    kids = live_children(project, C)
    if kids:
        notes.append(f"{C}'s live children ({', '.join(kids)}) now start from {C}'s snapshot.")
    rerun = [P] + [i.name for i in plan.impacts if i.keys or i.rules or i.scripts]
    notes.append("To see what reruns: 'snakemake -n' in " + ", ".join(f"results/{n}" for n in rerun) + ".")
    return Outcome(
        f"Promoted {C} into {P}; {C} is now frozen.",
        changed=sorted(set(changed)),
        commit_message=f"Promote {C} into {P}",
        notes=notes,
    )


__all__ = ["make_plan", "promote", "render"]
