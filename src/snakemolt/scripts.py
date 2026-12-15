"""Private per-analysis managed scripts (``workflow/analysis_scripts/<analysis>/``).

A managed script overrides the executable ``script:`` of a rule without modifying the shared
workflow or module file. Bindings live in ``workflow/analysis_scripts/<analysis>/manifest.yaml``
keyed by canonical rule name and resolve along the same live chain as configuration (nearest wins,
stopping at a frozen analysis).
"""

from __future__ import annotations

import ast
import hashlib
import keyword
import os
import re
from dataclasses import dataclass
from pathlib import Path

from . import gitutil, overrides, yamlio
from .errors import SnakemoltError
from .project import Project
from .resolve import Resolved
from .scan import scan_text

MANIFEST_SCHEMA_VERSION = 1
SCRIPT_FINGERPRINT_VERSION = 1
SUPPORTED_EXTENSIONS = frozenset({".py", ".R", ".sh"})

_IDENT_RE = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*\Z")
_SHA256_RE = re.compile(r"^[0-9a-f]{64}\Z")
_REMOTE_RE = re.compile(r"^[A-Za-z][A-Za-z0-9+.-]*://")
_EXEC_DIRECTIVE_RE = re.compile(
    r"^(?P<indent>[ \t]+)(?P<kind>script|shell|run|notebook|wrapper|cwl|template_engine)\s*:(?P<rest>.*)$"
)
_MODULE_RE = re.compile(r"^\s*module\s+(?P<name>\w+)\s*:")
_SNAKEFILE_RE = re.compile(r"snakefile\s*:\s*(?:SM\.path\(\s*)?['\"](?P<path>[^'\"]+)['\"]")
_R_SOURCE_RE = re.compile(r"\b(?:sys\.)?source\s*\(|\bbox::use\s*\(\s*\.\.?/")
_SH_SOURCE_RE = re.compile(
    r"(?:^\s*|[;&|{(]\s*|\b(?:then|do|else)\s+)(?:source|\.)\s+\S|\bBASH_SOURCE\b|\bdirname\s+[\"']?\$0\b"
)


def sha256_bytes(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def check_rule_ident(name: str, what: str = "rule name") -> str:
    if not isinstance(name, str) or not _IDENT_RE.match(name) or keyword.iskeyword(name):
        raise SnakemoltError(f"Invalid {what} {name!r}: expected a Snakemake rule identifier.")
    return name


def _validate_rel_script_path(rel_path: str, where: str, rule: str) -> Path:
    if not isinstance(rel_path, str) or not rel_path:
        raise SnakemoltError(f"{where}: binding for {rule!r} has an empty or non-string 'path'.")
    if "\x00" in rel_path or "\\" in rel_path:
        raise SnakemoltError(f"{where}: binding for {rule!r} has invalid path {rel_path!r}.")
    if rel_path.startswith("/") or _REMOTE_RE.match(rel_path):
        raise SnakemoltError(f"{where}: binding for {rule!r} must use a relative path inside its managed directory, not {rel_path!r}.")
    parts = rel_path.split("/")
    if any(p in ("", ".", "..") for p in parts):
        raise SnakemoltError(f"{where}: binding for {rule!r} cannot escape or normalize its managed directory ({rel_path!r}).")
    return Path(*parts)


def _check_no_symlinks_under(base: Path, target: Path, where: str) -> None:
    """Reject any symlink component from ``base`` (inclusive) through ``target`` (inclusive)."""
    if base.is_symlink():
        raise SnakemoltError(f"{where}: managed scripts directory {base} must not be a symlink.")
    try:
        rel = target.relative_to(base)
    except ValueError:
        raise SnakemoltError(f"{where}: path {target} escapes managed directory {base}.") from None
    cur = base
    for part in rel.parts:
        cur = cur / part
        if cur.is_symlink():
            raise SnakemoltError(f"{where}: managed script path {cur} must not be a symlink.")


def _check_contained_regular(project: Project, analysis: str, abs_path: Path, where: str) -> None:
    _check_no_symlinks_under(project.analysis_scripts_dir, abs_path, where)
    if not project.exact_exists(abs_path):
        raise SnakemoltError(f"{where}: managed script {project.rel(abs_path)} does not exist (or spelling differs).")
    if abs_path.is_symlink() or not abs_path.is_file():
        raise SnakemoltError(f"{where}: managed script {project.rel(abs_path)} must be a regular file, not a symlink or directory.")
    base_real = project.scripts_dir(analysis).resolve()
    target_real = abs_path.resolve()
    if base_real not in target_real.parents:
        raise SnakemoltError(f"{where}: managed script {project.rel(abs_path)} escapes {project.rel(project.scripts_dir(analysis))}.")


@dataclass
class Binding:
    rule: str
    owner: str
    rel_path: str  # relative to workflow/analysis_scripts/<owner>/
    abs_path: Path
    source_owner: str
    source_path: str | None
    base_sha256: str
    base_rule: str | None = None
    sha256: str | None = None  # current digest (populated when validated/read)


def dump_manifest(analysis: str, bindings: dict[str, dict]) -> str:
    header = f"# Written by snakemolt: private script bindings for analysis {analysis}. Do not edit.\n"
    data = {
        "schema_version": MANIFEST_SCHEMA_VERSION,
        "analysis": analysis,
        "bindings": dict(sorted(bindings.items())),
    }
    return header + yamlio.dumps(data)


def binding_to_entry(b: Binding) -> dict:
    entry: dict = {
        "path": b.rel_path,
        "source_owner": b.source_owner,
        "base_sha256": b.base_sha256,
    }
    if b.source_path is not None:
        entry["source_path"] = b.source_path
    if b.base_rule is not None:
        entry["base_rule"] = b.base_rule
    return entry


def parse_manifest(text: str, project: Project, analysis: str, where: str) -> dict[str, Binding]:
    raw = yamlio.loads(text, source=where)
    if not raw:
        return {}
    ver = raw.get("schema_version")
    if ver != MANIFEST_SCHEMA_VERSION:
        raise SnakemoltError(f"{where}: unsupported script manifest schema_version {ver!r} (expected {MANIFEST_SCHEMA_VERSION}).")
    if raw.get("analysis") != analysis:
        raise SnakemoltError(f"{where}: manifest is for analysis {raw.get('analysis')!r}, not {analysis!r}.")
    raw_bindings = raw.get("bindings")
    if raw_bindings is None:
        return {}
    if not isinstance(raw_bindings, dict):
        raise SnakemoltError(f"{where}: 'bindings' must be a mapping.")
    allowed_keys = {"path", "source_owner", "source_path", "base_sha256", "base_rule"}
    out: dict[str, Binding] = {}
    base_dir = project.scripts_dir(analysis)
    for rule, entry in raw_bindings.items():
        if not isinstance(rule, str):
            raise SnakemoltError(f"{where}: binding key {rule!r} must be a string.")
        check_rule_ident(rule, f"rule in {where}")
        if not isinstance(entry, dict):
            raise SnakemoltError(f"{where}: binding for {rule!r} must be a mapping.")
        unknown = set(entry) - allowed_keys
        if unknown:
            raise SnakemoltError(f"{where}: binding for {rule!r} has unknown key(s): {', '.join(sorted(unknown))}.")
        rel_obj = _validate_rel_script_path(entry.get("path"), where, rule)
        source_owner = entry.get("source_owner")
        if not isinstance(source_owner, str) or not source_owner:
            raise SnakemoltError(f"{where}: binding for {rule!r} must record a non-empty 'source_owner'.")
        source_path = entry.get("source_path")
        if source_path is not None and not isinstance(source_path, str):
            raise SnakemoltError(f"{where}: binding for {rule!r} has non-string 'source_path'.")
        base_sha = entry.get("base_sha256")
        if not isinstance(base_sha, str) or not _SHA256_RE.match(base_sha):
            raise SnakemoltError(f"{where}: binding for {rule!r} must have a 64-hex lowercase 'base_sha256'.")
        base_rule = entry.get("base_rule")
        if base_rule is not None and not isinstance(base_rule, str):
            raise SnakemoltError(f"{where}: binding for {rule!r} has non-string 'base_rule'.")
        out[rule] = Binding(
            rule=rule,
            owner=analysis,
            rel_path=rel_obj.as_posix(),
            abs_path=base_dir / rel_obj,
            source_owner=source_owner,
            source_path=source_path,
            base_sha256=base_sha,
            base_rule=base_rule,
        )
    return out


def load_manifest(project: Project, analysis: str, *,
                  overlay: dict[Path, str | bytes | None] | None = None) -> dict[str, Binding]:
    mf = project.scripts_manifest(analysis)
    where = project.rel(mf)
    if overlay is not None and mf in overlay:
        val = overlay[mf]
        if val is None:
            return {}
        text = val.decode("utf-8") if isinstance(val, bytes) else val
        return parse_manifest(text, project, analysis, where)
    if not os.path.lexists(mf):
        return {}
    _check_no_symlinks_under(project.analysis_scripts_dir, mf, where)
    if not project.exact_exists(mf):
        raise SnakemoltError(f"{where}: filename spelling differs from {analysis!r}.")
    if not mf.is_file():
        raise SnakemoltError(f"{where}: manifest must be a regular file.")
    return parse_manifest(mf.read_text(), project, analysis, where)


def read_binding_bytes(project: Project, binding: Binding, *,
                       overlay: dict[Path, str | bytes | None] | None = None) -> bytes:
    where = project.rel(project.scripts_manifest(binding.owner))
    if overlay is not None and binding.abs_path in overlay:
        val = overlay[binding.abs_path]
        if val is None:
            raise SnakemoltError(f"{where}: managed script {project.rel(binding.abs_path)} does not exist.")
        return val if isinstance(val, bytes) else val.encode("utf-8")
    _check_contained_regular(project, binding.owner, binding.abs_path, where)
    return binding.abs_path.read_bytes()


def chain_analyses(resolved: Resolved) -> list[str]:
    return [resolved.name] if resolved.frozen else list(resolved.chain)


def resolve_bindings(project: Project, resolved: Resolved, *,
                     overlay: dict[Path, str | bytes | None] | None = None) -> dict[str, Binding]:
    """Resolve effective managed script bindings along ``resolved``'s chain (nearest wins)."""
    effective: dict[str, Binding] = {}
    for analysis in chain_analyses(resolved):
        own = load_manifest(project, analysis, overlay=overlay)
        for rule, binding in own.items():
            data = read_binding_bytes(project, binding, overlay=overlay)
            binding.sha256 = sha256_bytes(data)
            effective[rule] = binding
    return effective


def check_supersedes_compat(override_plan: overrides.OverridePlan, bindings: dict[str, Binding],
                            resolved: Resolved) -> list[str]:
    """Report when an effective managed script comes from an ancestor bypassed by ``@supersedes``."""
    problems: list[str] = []
    chain = chain_analyses(resolved)
    pos = {name: i for i, name in enumerate(chain)}
    for root, binding in sorted(bindings.items()):
        vs = override_plan.versions.get(root)
        if not vs:
            continue
        owner_pos = pos.get(binding.owner, -1)
        by_name = {v.name: v for v in vs}
        for v in vs:
            if not v.supersedes or v.analysis not in pos:
                continue
            v_pos = pos[v.analysis]
            if v_pos <= owner_pos:
                continue  # binding was defined at or after the superseding rule
            sup = by_name.get(v.supersedes)
            if sup is not None and sup.analysis in pos and pos[sup.analysis] >= owner_pos:
                # Check whether the binding's owner is strictly above the base v extends from.
                base_v = by_name.get(v.extends)
                base_pos = pos[base_v.analysis] if (base_v and base_v.analysis in pos) else -1
                if owner_pos > base_pos:
                    problems.append(
                        f"Rule {v.name!r} supersedes {v.supersedes!r}, bypassing {binding.owner}'s "
                        f"version of {root!r}, while still inheriting {binding.owner}'s private script "
                        f"binding ({binding.rel_path}). Add an explicit private script in {v.analysis} "
                        f"or reconcile the override."
                    )
    return problems


def candidate_files(project: Project, resolved: Resolved) -> list[Path]:
    """Tracked manifest and managed script paths read along ``resolved``'s chain (missing included)."""
    out: list[Path] = []
    for analysis in chain_analyses(resolved):
        mf = project.scripts_manifest(analysis)
        out.append(mf)
        if os.path.lexists(mf) and mf.is_file() and not mf.is_symlink():
            try:
                bindings = load_manifest(project, analysis)
            except SnakemoltError:
                continue
            for b in bindings.values():
                out.append(b.abs_path)
    return out


def managed_files_of(project: Project, analysis: str) -> tuple[list[Path], list[Path]]:
    """Return ``(managed_files, unmanaged_files)`` under ``workflow/analysis_scripts/<analysis>/``."""
    d = project.scripts_dir(analysis)
    if not os.path.lexists(d):
        return [], []
    if d.is_symlink():
        raise SnakemoltError(f"{project.rel(d)} is a symlink; managed script directories must be real directories.")
    mf = project.scripts_manifest(analysis)
    expected: set[Path] = set()
    managed: list[Path] = []
    if os.path.lexists(mf):
        expected.add(mf)
        managed.append(mf)
        bindings = load_manifest(project, analysis)
        for b in bindings.values():
            expected.add(b.abs_path)
            if os.path.lexists(b.abs_path):
                managed.append(b.abs_path)
    unmanaged: list[Path] = []
    for dirpath, dirnames, filenames in os.walk(d):
        base = Path(dirpath)
        for dn in sorted(dirnames):
            dp = base / dn
            if dp.is_symlink():
                unmanaged.append(dp)
        for fn in sorted(filenames):
            fp = base / fn
            if fn == ".DS_Store":
                continue
            if fp not in expected:
                unmanaged.append(fp)
    return sorted(set(managed)), sorted(set(unmanaged))


def check_supported_script(path: Path, *, sibling_dir: Path | None = None) -> None:
    """Reject unsupported extensions and known non-standalone local dependencies.

    ``sibling_dir`` is where sibling imports would have resolved (the original script's directory
    when ``path`` is a private copy); it defaults to ``path``'s own directory.
    """
    ext = path.suffix
    if ext not in SUPPORTED_EXTENSIONS:
        raise SnakemoltError(
            f"Unsupported script type {ext or '(none)'!r} for {path.name!r}; "
            f"supported standalone extensions are {', '.join(sorted(SUPPORTED_EXTENSIONS))}."
        )
    try:
        text = path.read_text(encoding="utf-8")
    except UnicodeDecodeError:
        raise SnakemoltError(f"Script {path.name!r} is not valid UTF-8 text and cannot be inspected for dependencies.") from None
    parent = sibling_dir if sibling_dir is not None else path.parent
    if ext == ".py":
        try:
            tree = ast.parse(text, filename=str(path))
        except SyntaxError as e:
            raise SnakemoltError(f"Cannot parse Python script {path.name!r}: {e}.") from None
        for node in ast.walk(tree):
            if isinstance(node, ast.ImportFrom):
                if node.level and node.level > 0:
                    raise SnakemoltError(
                        f"Script {path.name!r}:{node.lineno} uses a relative import; "
                        "only standalone local scripts can be copied privately."
                    )
                if node.module:
                    top = node.module.split(".", 1)[0]
                    if (parent / f"{top}.py").exists() or (parent / top / "__init__.py").exists() or (parent / top).is_dir():
                        raise SnakemoltError(
                            f"Script {path.name!r}:{node.lineno} imports sibling module {top!r} "
                            f"from {parent.name}/; only standalone local scripts can be copied privately."
                        )
            elif isinstance(node, ast.Import):
                for alias in node.names:
                    top = alias.name.split(".", 1)[0]
                    if (parent / f"{top}.py").exists() or (parent / top / "__init__.py").exists() or (parent / top).is_dir():
                        raise SnakemoltError(
                            f"Script {path.name!r}:{node.lineno} imports sibling module {top!r} "
                            f"from {parent.name}/; only standalone local scripts can be copied privately."
                        )
            elif isinstance(node, ast.Name) and node.id == "__file__":
                raise SnakemoltError(
                    f"Script {path.name!r}:{node.lineno} references '__file__', which may depend on "
                    "companion files in its original directory; only standalone local scripts can be copied privately."
                )
    elif ext == ".R":
        for i, line in enumerate(text.splitlines(), 1):
            code = line.split("#", 1)[0]
            if _R_SOURCE_RE.search(code):
                raise SnakemoltError(
                    f"Script {path.name!r}:{i} calls source()/box::use() on a local file; "
                    "only standalone local scripts can be copied privately."
                )
    elif ext == ".sh":
        for i, line in enumerate(text.splitlines(), 1):
            stripped = line.strip()
            if stripped.startswith("#"):
                continue
            if _SH_SOURCE_RE.search(line):
                raise SnakemoltError(
                    f"Script {path.name!r}:{i} sources a helper or inspects its own directory; "
                    "only standalone local scripts can be copied privately."
                )


_R_CONFIG_RE = re.compile(r"snakemake@config((?:\s*(?:\[\[\s*[\"'][^\"']+[\"']\s*\]\]|\$[A-Za-z_.][\w.]*))+)")
_R_CONFIG_SEG_RE = re.compile(r"\[\[\s*[\"']([^\"']+)[\"']\s*\]\]|\$([A-Za-z_.][\w.]*)")
_SH_CONFIG_RE = re.compile(r"\$\{snakemake_config\[[\"']?([^\]\"'}]+)[\"']?\]\}")


def script_config_paths(data: bytes, ext: str) -> list[tuple[tuple[str, ...], int]]:
    """Config keys a script reads with literal keys: ``[(path, line)]`` (best effort, static).

    Python: ``snakemake.config["a"]["b"]`` and one-argument ``snakemake.config.get("a")``.
    R: ``snakemake@config[["a"]]`` / ``snakemake@config$a``. Bash: ``${snakemake_config[a]}``.
    """
    try:
        text = data.decode("utf-8")
    except UnicodeDecodeError:
        return []
    out: list[tuple[tuple[str, ...], int]] = []
    if ext == ".py":
        try:
            tree = ast.parse(text)
        except SyntaxError:
            return []
        parents: dict[int, ast.AST] = {}
        for node in ast.walk(tree):
            for child in ast.iter_child_nodes(node):
                parents[id(child)] = node
        for node in ast.walk(tree):
            if not (isinstance(node, ast.Attribute) and node.attr == "config"
                    and isinstance(node.value, ast.Name) and node.value.id == "snakemake"):
                continue
            path: list[str] = []
            cur: ast.AST = node
            while True:
                par = parents.get(id(cur))
                if (isinstance(par, ast.Subscript) and par.value is cur
                        and isinstance(par.slice, ast.Constant) and isinstance(par.slice.value, str)):
                    path.append(par.slice.value)
                    cur = par
                    continue
                if isinstance(par, ast.Attribute) and par.attr == "get" and par.value is cur:
                    call = parents.get(id(par))
                    if (isinstance(call, ast.Call) and call.func is par and len(call.args) == 1
                            and not call.keywords and isinstance(call.args[0], ast.Constant)
                            and isinstance(call.args[0].value, str)):
                        path.append(call.args[0].value)
                break
            if path:
                out.append((tuple(path), node.lineno))
    elif ext == ".R":
        for i, line in enumerate(text.splitlines(), 1):
            code = line.split("#", 1)[0]
            for m in _R_CONFIG_RE.finditer(code):
                segs = [a or b for a, b in _R_CONFIG_SEG_RE.findall(m.group(1))]
                if segs:
                    out.append((tuple(segs), i))
    elif ext == ".sh":
        for i, line in enumerate(text.splitlines(), 1):
            if line.strip().startswith("#"):
                continue
            for m in _SH_CONFIG_RE.finditer(line):
                out.append(((m.group(1),), i))
    return out


# --- static shared workflow script catalog ------------------------------------------------


@dataclass
class RuleScriptInfo:
    name: str
    local_name: str
    rel: str  # defining Snakefile/.smk, project-relative
    line: int
    kind: str  # rule | checkpoint
    fingerprint: str
    exec_kind: str | None  # script | shell | run | notebook | wrapper | cwl | template_engine | None
    script_rel: str | None  # project-relative POSIX path if statically resolved & local
    script_error: str | None  # why script_rel could not be resolved


def _extract_exec_directive(block: str) -> tuple[str | None, str | None, str | None]:
    """Return ``(exec_kind, expr, error)`` for a rule block's execution directive."""
    lines = block.splitlines()
    if not lines:
        return None, None, None
    header_indent = len(lines[0]) - len(lines[0].lstrip())
    found: list[tuple[str, str, int, int]] = []
    # Find the rule body indentation (first non-empty, non-comment directive line).
    body_indent: int | None = None
    i = 1
    in_triple: str | None = None
    while i < len(lines):
        raw = lines[i]
        if in_triple:
            if in_triple in raw:
                in_triple = None
            i += 1
            continue
        stripped = raw.strip()
        if not stripped or stripped.startswith("#"):
            i += 1
            continue
        ind = len(raw) - len(raw.lstrip())
        if ind <= header_indent:
            break
        if body_indent is None:
            body_indent = ind
        m = _EXEC_DIRECTIVE_RE.match(raw)
        if m:
            kind = m.group("kind")
            rest = m.group("rest")
            # Strip trailing inline comment outside quotes for single-line expr.
            expr_lines = [rest.strip()] if rest.strip() else []
            j = i + 1
            while j < len(lines):
                nxt = lines[j]
                ns = nxt.strip()
                if not ns or ns.startswith("#"):
                    j += 1
                    continue
                if len(nxt) - len(nxt.lstrip()) <= ind:
                    break
                expr_lines.append(ns)
                j += 1
            found.append((kind, "\n".join(expr_lines), ind, i + 1))
            i = j
            continue
        for q in ('"""', "'''"):
            if raw.count(q) % 2 == 1:
                in_triple = q
        i += 1
    if not found:
        return None, None, None
    scripts_found = [f for f in found if f[0] == "script"]
    if len(scripts_found) > 1:
        return "script", None, "defines multiple 'script:' directives"
    if scripts_found:
        kind, expr, ind, _ = scripts_found[0]
        if body_indent is not None and ind != body_indent:
            return "script", None, "has a conditional or nested 'script:' directive"
        return kind, expr, None
    return found[0][0], found[0][1], None


def _parse_static_script_expr(expr: str, defining_rel: str) -> tuple[str | None, str | None]:
    """Parse a ``script:`` expression into a normalized project-relative POSIX path, or error."""
    if not expr or not expr.strip():
        return None, "has an empty 'script:' directive"
    cleaned = expr.strip()
    # Reject implicit multi-line concatenation with comments? ast.parse handles single expression + trailing comments.
    try:
        tree = ast.parse(cleaned, mode="eval")
    except SyntaxError:
        return None, f"cannot statically parse script expression {cleaned!r}"
    node = tree.body
    sm_path = False
    raw_str: str | None = None
    if isinstance(node, ast.Constant) and isinstance(node.value, str):
        raw_str = node.value
    elif (isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute)
          and node.func.attr == "path" and isinstance(node.func.value, ast.Name)
          and node.func.value.id == "SM" and len(node.args) == 1 and not node.keywords
          and isinstance(node.args[0], ast.Constant) and isinstance(node.args[0].value, str)):
        sm_path = True
        raw_str = node.args[0].value
    else:
        return None, f"uses a dynamic or non-literal script expression {cleaned!r}"
    if "{" in raw_str or "}" in raw_str:
        return None, f"uses a dynamic wildcard/param script template {raw_str!r}"
    if _REMOTE_RE.match(raw_str):
        return None, f"uses a remote script URI {raw_str!r}"
    if raw_str.startswith("/"):
        return None, f"uses an absolute script path {raw_str!r} outside relative workflow layout"
    if sm_path:
        joined = os.path.normpath(os.path.join("workflow", raw_str))
    else:
        joined = os.path.normpath(os.path.join(os.path.dirname(defining_rel), raw_str))
    posix = Path(joined).as_posix()
    if posix == ".." or posix.startswith("../"):
        return None, f"script path {raw_str!r} escapes the project root"
    return posix, None


def _module_files_in(text: str) -> dict[str, str]:
    """Map module name -> snakefile path (relative to workflow/) from a Snakefile."""
    out: dict[str, str] = {}
    cur: str | None = None
    cur_indent = 0
    for line in text.splitlines():
        s = line.strip()
        if not s or s.startswith("#"):
            continue
        ind = len(line) - len(line.lstrip())
        m = _MODULE_RE.match(line)
        if m:
            cur = m.group("name")
            cur_indent = ind
            continue
        if cur is not None:
            if ind <= cur_indent:
                cur = None
            else:
                sm = _SNAKEFILE_RE.search(line)
                if sm:
                    out[cur] = sm.group("path")
    return out


def shared_rules_catalog(
    project: Project,
    *,
    files_map: dict[str, str] | None = None,
    analysis_names: set[str] | None = None,
) -> tuple[dict[str, RuleScriptInfo], set[str]]:
    """Statically index shared workflow & module rules (never executes Python).

    Returns ``(catalog, ambiguous_names)`` where keys are canonical workflow rule names.
    When ``files_map`` is given, maps project-relative POSIX path -> text instead of reading disk.
    """
    analyses = set(project.analyses()) if analysis_names is None else set(analysis_names)
    sources: dict[str, str] = {}
    if files_map is not None:
        sources = dict(files_map)
    else:
        wf = project.workflow_dir
        if wf.is_dir():
            for p in sorted(wf.rglob("*")):
                rel_wf = p.relative_to(wf)
                if (not p.is_file() or any(part.startswith(".") for part in rel_wf.parts)
                        or rel_wf.parts[0] in ("profiles", "analysis_scripts")):
                    continue
                if rel_wf.parts[0] == "rules" and len(rel_wf.parts) == 2 and p.stem in analyses:
                    continue
                if p.name == "Snakefile" or p.suffix in (".smk", ".snakefile"):
                    sources[p.relative_to(project.root).as_posix()] = p.read_text()

    imports: list[tuple[str, str, str | None]] = []  # (module_name, base_pattern, new_pattern)
    alias: dict[str, list[str]] = {}  # module_dir_name -> module names (one directory may back several)
    module_rules: dict[str, list[RuleScriptInfo]] = {}
    direct_rules: list[RuleScriptInfo] = []

    for rel, text in sorted(sources.items()):
        rel_p = Path(rel)
        if not rel_p.parts or rel_p.parts[0] != "workflow":
            continue
        rel_wf = Path(*rel_p.parts[1:])
        is_mod = rel_wf.parts[0] == "modules" and len(rel_wf.parts) > 2
        mod_dir = rel_wf.parts[1] if is_mod else None
        if not is_mod:
            for mname, sf_path in _module_files_in(text).items():
                parts = Path(sf_path).parts
                if len(parts) > 1 and parts[0] == "modules":
                    names = alias.setdefault(parts[1], [])
                    if mname not in names:
                        names.append(mname)
        scanned = scan_text(text, rel)
        if not is_mod:
            for u in scanned.use_rules:
                if u.module:
                    imports.append((u.module, u.base, u.new))
        for r in scanned.rules:
            blk = overrides.block_text(text, r.line)
            exec_kind, expr, err = _extract_exec_directive(blk)
            s_rel, s_err = (None, err)
            if exec_kind == "script" and err is None:
                s_rel, s_err = _parse_static_script_expr(expr or "", rel)
            info = RuleScriptInfo(
                name=r.name,
                local_name=r.name,
                rel=rel,
                line=r.line,
                kind=r.kind,
                fingerprint=overrides.fingerprint(blk),
                exec_kind=exec_kind,
                script_rel=s_rel,
                script_error=s_err,
            )
            if is_mod and mod_dir is not None:
                module_rules.setdefault(mod_dir, []).append(info)
            else:
                direct_rules.append(info)

    catalog: dict[str, RuleScriptInfo] = {}
    ambiguous: set[str] = set()

    def register(name: str, info: RuleScriptInfo) -> None:
        if name in catalog:
            ambiguous.add(name)
        else:
            catalog[name] = RuleScriptInfo(
                name=name,
                local_name=info.local_name,
                rel=info.rel,
                line=info.line,
                kind=info.kind,
                fingerprint=info.fingerprint,
                exec_kind=info.exec_kind,
                script_rel=info.script_rel,
                script_error=info.script_error,
            )

    for info in direct_rules:
        register(info.name, info)

    # Map module_name -> list of rules in that module directory
    for mod_dir, rlist in sorted(module_rules.items()):
        for mod_name in alias.get(mod_dir, [mod_dir]):
            mod_imports = [(b, n) for m, b, n in imports if m == mod_name]
            if not mod_imports:
                continue
            for r in rlist:
                for base_pat, new_pat in mod_imports:
                    if base_pat == "*":
                        if not new_pat:
                            mapped = r.local_name
                        elif "*" in new_pat:
                            mapped = new_pat.replace("*", r.local_name)
                        else:
                            mapped = new_pat + r.local_name
                        register(mapped, r)
                    elif base_pat == r.local_name:
                        if not new_pat:
                            mapped = r.local_name
                        elif "*" in new_pat:
                            mapped = new_pat.replace("*", r.local_name)
                        else:
                            mapped = new_pat
                        register(mapped, r)
    return catalog, ambiguous


def resolve_rule_script_info(
    project: Project,
    rule_name: str,
    *,
    override_plan: overrides.OverridePlan | None = None,
) -> RuleScriptInfo:
    """Resolve static script info for a canonical shared rule (or added rule in ``override_plan``)."""
    root = override_plan.root_of(rule_name) if override_plan is not None else rule_name
    catalog, ambiguous = shared_rules_catalog(project)
    if root in ambiguous:
        raise SnakemoltError(
            f"Rule {root!r} is defined ambiguously in multiple workflow/module locations; cannot safely select its script."
        )
    if root in catalog:
        return catalog[root]
    if override_plan is not None:
        for rname, _analysis, f in override_plan.new_rules:
            if rname == root and f.is_file():
                text = f.read_text()
                line = override_plan.lines[rname]
                blk = overrides.block_text(text, line)
                exec_kind, expr, err = _extract_exec_directive(blk)
                rel = project.rel(f)
                s_rel, s_err = (None, err)
                if exec_kind == "script" and err is None:
                    s_rel, s_err = _parse_static_script_expr(expr or "", rel)
                return RuleScriptInfo(
                    name=rname, local_name=rname, rel=rel, line=line, kind="rule",
                    fingerprint=overrides.fingerprint(blk), exec_kind=exec_kind,
                    script_rel=s_rel, script_error=s_err,
                )
    raise SnakemoltError(
        f"No rule {root!r} found in the project's Snakefiles or modules "
        "(module rules carry their import prefix, e.g. stats_top_words)."
    )


def resolve_shared_script(project: Project, rule_name: str, *,
                          override_plan: overrides.OverridePlan | None = None) -> Path:
    """Return the local Path of a rule's shared ``script:`` file, or raise ``SnakemoltError``."""
    info = resolve_rule_script_info(project, rule_name, override_plan=override_plan)
    if info.exec_kind != "script":
        kind = info.exec_kind or "no execution directive"
        raise SnakemoltError(
            f"Rule {info.name!r} ({info.rel}:{info.line}) uses {kind!r}, not 'script:'."
        )
    if info.script_error or not info.script_rel:
        raise SnakemoltError(
            f"Cannot resolve script of rule {info.name!r} ({info.rel}:{info.line}): {info.script_error}."
        )
    abs_p = project.root / info.script_rel
    if not abs_p.is_file():
        raise SnakemoltError(
            f"Script {info.script_rel!r} of rule {info.name!r} does not exist."
        )
    if not gitutil.in_tree(project.root, abs_p):
        raise SnakemoltError(
            f"Script {info.script_rel!r} of rule {info.name!r} resolves outside the project root."
        )
    return abs_p


def effective_summary(
    project: Project,
    resolved: Resolved,
    override_plan: overrides.OverridePlan | None = None,
    *,
    overlay: dict[Path, str | bytes | None] | None = None,
    catalog: dict[str, RuleScriptInfo] | None = None,
) -> dict[str, dict]:
    """Static summary ``{root: {path, owner, sha256}}`` for scripts of ``resolved``."""
    if catalog is None:
        catalog, _amb = shared_rules_catalog(project)
    out: dict[str, dict] = {}
    for root, info in sorted(catalog.items()):
        if info.exec_kind == "script" and info.script_rel:
            abs_p = project.root / info.script_rel
            if overlay is not None and abs_p in overlay:
                val = overlay[abs_p]
                if val is not None:
                    data = val if isinstance(val, bytes) else val.encode("utf-8")
                    out[root] = {"path": info.script_rel, "owner": "shared", "sha256": sha256_bytes(data)}
            elif abs_p.is_file() and gitutil.in_tree(project.root, abs_p):
                out[root] = {"path": info.script_rel, "owner": "shared", "sha256": sha256_bytes(abs_p.read_bytes())}
    bindings = resolve_bindings(project, resolved, overlay=overlay)
    for root, b in bindings.items():
        out[root] = {
            "path": project.rel(b.abs_path),
            "owner": b.owner,
            "sha256": b.sha256,
        }
    return dict(sorted(out.items()))


def shared_rules_evidence(project: Project, *, files_map: dict[str, str] | None = None,
                          bytes_reader=None, analysis_names: set[str] | None = None) -> dict[str, dict]:
    """Capture ``{root: {file, fingerprint, script}}`` for lineage baseline evidence."""
    catalog, ambiguous = shared_rules_catalog(project, files_map=files_map, analysis_names=analysis_names)
    out: dict[str, dict] = {}
    for root, info in sorted(catalog.items()):
        if root in ambiguous:
            continue
        script_ev = None
        if info.exec_kind == "script" and info.script_rel:
            data: bytes | None = None
            if bytes_reader is not None:
                data = bytes_reader(info.script_rel)
            else:
                abs_p = project.root / info.script_rel
                if abs_p.is_file() and gitutil.in_tree(project.root, abs_p):
                    data = abs_p.read_bytes()
            if data is not None:
                script_ev = {"path": info.script_rel, "sha256": sha256_bytes(data)}
        out[root] = {
            "file": info.rel,
            "fingerprint": info.fingerprint,
            "script": script_ev,
        }
    return out


# --- lifecycle helpers --------------------------------------------------------------------


def file_stat(path: Path) -> dict:
    """``{"mode", "mtime_ns"}`` of ``path``, so a copy keeps both (Snakemake reruns on newer script mtimes)."""
    st = path.stat()
    return {"mode": st.st_mode & 0o777, "mtime_ns": st.st_mtime_ns}


def freeze_script_changes(
    project: Project, name: str, resolved: Resolved,
) -> tuple[dict[Path, str | bytes], list[str], dict[Path, dict]]:
    """Materialize independent copies of inherited managed script bindings when freezing ``name``.

    Returns ``(writes, copied_rels, stats)``; ``stats`` maps each copy to its source's mode and mtime.
    """
    effective = resolve_bindings(project, resolved)
    if not effective:
        return {}, [], {}
    inherited = [b for b in effective.values() if b.owner != name]
    if not inherited:
        return {}, [], {}
    own = load_manifest(project, name)
    entries = {r: binding_to_entry(b) for r, b in own.items()}
    writes: dict[Path, str | bytes] = {}
    copied: list[str] = []
    stats: dict[Path, dict] = {}
    for root, b in sorted(effective.items()):
        if b.owner == name:
            continue
        data = read_binding_bytes(project, b)
        fname = Path(b.rel_path).name
        rel_in_dir = f"{root}/{fname}"
        dst = project.scripts_dir(name) / rel_in_dir
        if os.path.lexists(dst) and dst not in writes:
            raise SnakemoltError(
                f"Cannot freeze {name}: destination {project.rel(dst)} already exists."
            )
        writes[dst] = data
        stats[dst] = file_stat(b.abs_path)
        entries[root] = {
            "path": rel_in_dir,
            "source_owner": b.owner,
            "source_path": project.rel(b.abs_path),
            "base_sha256": sha256_bytes(data),
            **({"base_rule": b.base_rule} if b.base_rule else {}),
        }
        copied.append(project.rel(b.abs_path))
    writes[project.scripts_manifest(name)] = dump_manifest(name, entries)
    return writes, copied, stats


def check_analysis_scripts(project: Project, name: str, resolved: Resolved,
                           override_plan: overrides.OverridePlan) -> list[str]:
    """Return error strings for ``name``'s script manifest, files, and compatibility."""
    errors: list[str] = []
    try:
        effective = resolve_bindings(project, resolved)
    except SnakemoltError as e:
        return [str(e)]
    errors.extend(check_supersedes_compat(override_plan, effective, resolved))
    for root, b in sorted(effective.items()):
        if b.owner != name:
            continue
        try:
            info = resolve_rule_script_info(project, root, override_plan=override_plan)
        except SnakemoltError as e:
            errors.append(f"script binding for {root!r}: {e}")
            continue
        if info.exec_kind != "script":
            errors.append(f"script binding for {root!r}: rule uses {info.exec_kind or 'no directive'!r}, not 'script:'.")
        elif info.script_error or not info.script_rel:
            errors.append(f"script binding for {root!r}: {info.script_error}.")
        elif Path(info.script_rel).suffix != b.abs_path.suffix:
            errors.append(
                f"script binding for {root!r}: extension {b.abs_path.suffix!r} does not match "
                f"rule script extension {Path(info.script_rel).suffix!r}."
            )
        else:
            # The copy runs from its private directory: dependencies on files next to the
            # original script (added while editing the copy) would break at run time.
            try:
                check_supported_script(b.abs_path, sibling_dir=(project.root / info.script_rel).parent)
            except SnakemoltError as e:
                errors.append(f"script binding for {root!r} ({project.rel(b.abs_path)}): {e}")
    return errors


# --- runtime binding into Snakemake workflow ----------------------------------------------


def _make_script_runner(bound_abs: str, cfg: dict):
    import snakemake.script as sm_script
    from snakemake import common as sm_common

    def _run_bound_script(
        input, output, params, wildcards, threads, resources, log, rule,
        conda_env, container_img, singularity_args, use_singularity, env_modules,
        bench_record, jobid, is_shell, bench_iteration, cleanup_scripts,
        shadow_dir, edit_notebook, conda_base_path, basedir, sourcecache_path,
        runtime_sourcecache_path, runtime_paths, **kwargs,
    ):
        sm_script.script(
            bound_abs, basedir, input, output, params, wildcards, threads, resources, log,
            cfg, rule, conda_env, conda_base_path, container_img, singularity_args,
            env_modules, bench_record, jobid, bench_iteration, cleanup_scripts,
            shadow_dir, sourcecache_path, runtime_sourcecache_path, runtime_paths,
        )

    setattr(_run_bound_script, sm_common.RULEFUNC_CONTEXT_MARKER, True)
    return _run_bound_script


def _script_str(entry) -> str:
    if hasattr(entry, "get_path_or_uri"):
        return str(entry.get_path_or_uri(secret_free=True))
    return str(entry)


def apply_to_workflow(ctx) -> tuple[dict[str, Binding], dict[str, dict]]:
    """Apply effective managed script bindings to ``ctx.workflow`` before DAG construction.

    Returns ``(managed_bindings, effective_scripts)`` keyed by canonical rule name.
    """
    project: Project = ctx.project
    resolved: Resolved = ctx.resolved
    oplan: overrides.OverridePlan = ctx.override_plan
    wf = ctx.workflow

    bindings = resolve_bindings(project, resolved)
    compat_errs = check_supersedes_compat(oplan, bindings, resolved)
    if compat_errs:
        raise SnakemoltError("\n".join(["Private script bindings cannot be used:", *("  " + e for e in compat_errs)]))

    registry = getattr(wf, "_rules", None)
    if bindings and registry is None:
        raise SnakemoltError("This Snakemake version does not expose '_rules', required for private script bindings.")

    effective: dict[str, dict] = {}
    for root, binding in sorted(bindings.items()):
        vs = oplan.versions.get(root, [])
        candidates = [v.name for v in reversed(vs)] + [root]
        active_name = next((n for n in candidates if n in registry), None)
        if active_name is None:
            raise SnakemoltError(
                f"Private script binding for rule {root!r} (owned by {binding.owner}) does not match "
                "any active rule in the workflow."
            )
        rule = registry[active_name]
        orig_script = getattr(rule, "script", None)
        if orig_script is None or getattr(rule, "shellcmd", None) is not None or getattr(rule, "wrapper", None) is not None or getattr(rule, "notebook", None) is not None:
            raise SnakemoltError(
                f"Private script binding for rule {root!r}: active rule {active_name!r} is not a 'script:' rule."
            )
        orig_str = _script_str(orig_script)
        if "{" in orig_str or "}" in orig_str:
            raise SnakemoltError(
                f"Private script binding for rule {root!r}: active rule {active_name!r} has a dynamic script template {orig_str!r}."
            )
        orig_ext = Path(orig_str).suffix
        if orig_ext and orig_ext != binding.abs_path.suffix:
            raise SnakemoltError(
                f"Private script binding for rule {root!r}: bound script {binding.rel_path!r} ({binding.abs_path.suffix}) "
                f"does not match rule {active_name!r} ({orig_ext})."
            )
        bound_abs = str(binding.abs_path.resolve())
        orig_fn = getattr(rule, "run_func", None)
        cfg = (getattr(orig_fn, "__globals__", None) or getattr(rule, "module_globals", None) or {}).get("config", ctx.config)
        runner = _make_script_runner(bound_abs, cfg)
        rule.script = bound_abs
        rule.run_func = runner
        ri = getattr(rule, "ruleinfo", None)
        if ri is not None:
            ri.script = bound_abs
            ri.func = runner
        effective[root] = {
            "path": project.rel(binding.abs_path),
            "owner": binding.owner,
            "sha256": binding.sha256,
        }

    # Also capture static local shared scripts for active rules without a managed binding.
    for rule in getattr(wf, "rules", ()) or ():
        root = oplan.root_of(rule.name)
        if root in effective:
            continue
        sc = getattr(rule, "script", None)
        if sc is None:
            continue
        sc_str = _script_str(sc)
        if "{" in sc_str or "}" in sc_str or _REMOTE_RE.match(sc_str):
            continue
        try:
            from snakemake.sourcecache import LocalSourceFile, infer_source_file

            bd = getattr(rule, "basedir", None)
            sf = infer_source_file(sc_str, infer_source_file(bd) if bd is not None else None)
            if not isinstance(sf, LocalSourceFile):
                continue
            abs_p = Path(sf.get_path_or_uri(secret_free=True)).resolve()
            if not abs_p.is_file():
                continue
            rel = project.rel(abs_p) if gitutil.in_tree(project.root, abs_p) else str(abs_p)
            effective[root] = {
                "path": rel,
                "owner": "shared",
                "sha256": sha256_bytes(abs_p.read_bytes()),
            }
        except Exception:
            continue
    return bindings, dict(sorted(effective.items()))
