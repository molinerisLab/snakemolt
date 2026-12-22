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
    if any(part in ("", ".", "..") for part in parts):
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
    current_path = base
    for part in rel.parts:
        current_path = current_path / part
        if current_path.is_symlink():
            raise SnakemoltError(f"{where}: managed script path {current_path} must not be a symlink.")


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


def binding_to_entry(binding: Binding) -> dict:
    entry: dict = {
        "path": binding.rel_path,
        "source_owner": binding.source_owner,
        "base_sha256": binding.base_sha256,
    }
    if binding.source_path is not None:
        entry["source_path"] = binding.source_path
    if binding.base_rule is not None:
        entry["base_rule"] = binding.base_rule
    return entry


def parse_manifest(text: str, project: Project, analysis: str, where: str) -> dict[str, Binding]:
    raw = yamlio.loads(text, source=where)
    if not raw:
        return {}
    schema_version = raw.get("schema_version")
    if schema_version != MANIFEST_SCHEMA_VERSION:
        raise SnakemoltError(
            f"{where}: unsupported script manifest schema_version {schema_version!r} (expected {MANIFEST_SCHEMA_VERSION})."
        )
    if raw.get("analysis") != analysis:
        raise SnakemoltError(f"{where}: manifest is for analysis {raw.get('analysis')!r}, not {analysis!r}.")
    raw_bindings = raw.get("bindings")
    if raw_bindings is None:
        return {}
    if not isinstance(raw_bindings, dict):
        raise SnakemoltError(f"{where}: 'bindings' must be a mapping.")
    allowed_keys = {"path", "source_owner", "source_path", "base_sha256", "base_rule"}
    bindings: dict[str, Binding] = {}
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
        relative_script_path = _validate_rel_script_path(entry.get("path"), where, rule)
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
        bindings[rule] = Binding(
            rule=rule,
            owner=analysis,
            rel_path=relative_script_path.as_posix(),
            abs_path=base_dir / relative_script_path,
            source_owner=source_owner,
            source_path=source_path,
            base_sha256=base_sha,
            base_rule=base_rule,
        )
    return bindings


def load_manifest(project: Project, analysis: str, *,
                  overlay: dict[Path, str | bytes | None] | None = None) -> dict[str, Binding]:
    manifest_path = project.scripts_manifest(analysis)
    where = project.rel(manifest_path)
    if overlay is not None and manifest_path in overlay:
        overlay_value = overlay[manifest_path]
        if overlay_value is None:
            return {}
        text = overlay_value.decode("utf-8") if isinstance(overlay_value, bytes) else overlay_value
        return parse_manifest(text, project, analysis, where)
    if not os.path.lexists(manifest_path):
        return {}
    _check_no_symlinks_under(project.analysis_scripts_dir, manifest_path, where)
    if not project.exact_exists(manifest_path):
        raise SnakemoltError(f"{where}: filename spelling differs from {analysis!r}.")
    if not manifest_path.is_file():
        raise SnakemoltError(f"{where}: manifest must be a regular file.")
    return parse_manifest(manifest_path.read_text(), project, analysis, where)


def read_binding_bytes(project: Project, binding: Binding, *,
                       overlay: dict[Path, str | bytes | None] | None = None) -> bytes:
    where = project.rel(project.scripts_manifest(binding.owner))
    if overlay is not None and binding.abs_path in overlay:
        overlay_value = overlay[binding.abs_path]
        if overlay_value is None:
            raise SnakemoltError(f"{where}: managed script {project.rel(binding.abs_path)} does not exist.")
        return overlay_value if isinstance(overlay_value, bytes) else overlay_value.encode("utf-8")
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
    chain_positions = {name: index for index, name in enumerate(chain)}
    for root, binding in sorted(bindings.items()):
        versions = override_plan.versions.get(root)
        if not versions:
            continue
        owner_position = chain_positions.get(binding.owner, -1)
        by_name = {version.name: version for version in versions}
        for version in versions:
            if not version.supersedes or version.analysis not in chain_positions:
                continue
            version_position = chain_positions[version.analysis]
            if version_position <= owner_position:
                continue  # binding was defined at or after the superseding rule
            superseded_version = by_name.get(version.supersedes)
            if (
                superseded_version is not None
                and superseded_version.analysis in chain_positions
                and chain_positions[superseded_version.analysis] >= owner_position
            ):
                # Check whether the binding's owner is strictly above the base ``version`` extends.
                base_version = by_name.get(version.extends)
                base_position = (
                    chain_positions[base_version.analysis]
                    if (base_version and base_version.analysis in chain_positions)
                    else -1
                )
                if owner_position > base_position:
                    problems.append(
                        f"Rule {version.name!r} supersedes {version.supersedes!r}, bypassing {binding.owner}'s "
                        f"version of {root!r}, while still inheriting {binding.owner}'s private script "
                        f"binding ({binding.rel_path}). Add an explicit private script in {version.analysis} "
                        f"or reconcile the override."
                    )
    return problems


def candidate_files(project: Project, resolved: Resolved) -> list[Path]:
    """Tracked manifest and managed script paths read along ``resolved``'s chain (missing included)."""
    out: list[Path] = []
    for analysis in chain_analyses(resolved):
        manifest_path = project.scripts_manifest(analysis)
        out.append(manifest_path)
        if os.path.lexists(manifest_path) and manifest_path.is_file() and not manifest_path.is_symlink():
            try:
                bindings = load_manifest(project, analysis)
            except SnakemoltError:
                continue
            for binding in bindings.values():
                out.append(binding.abs_path)
    return out


def managed_files_of(project: Project, analysis: str) -> tuple[list[Path], list[Path]]:
    """Return ``(managed_files, unmanaged_files)`` under ``workflow/analysis_scripts/<analysis>/``."""
    scripts_dir = project.scripts_dir(analysis)
    if not os.path.lexists(scripts_dir):
        return [], []
    if scripts_dir.is_symlink():
        raise SnakemoltError(
            f"{project.rel(scripts_dir)} is a symlink; managed script directories must be real directories."
        )
    manifest_path = project.scripts_manifest(analysis)
    expected: set[Path] = set()
    managed: list[Path] = []
    if os.path.lexists(manifest_path):
        expected.add(manifest_path)
        managed.append(manifest_path)
        bindings = load_manifest(project, analysis)
        for binding in bindings.values():
            expected.add(binding.abs_path)
            if os.path.lexists(binding.abs_path):
                managed.append(binding.abs_path)
    unmanaged: list[Path] = []
    for dirpath, dirnames, filenames in os.walk(scripts_dir):
        base = Path(dirpath)
        for directory_name in sorted(dirnames):
            directory_path = base / directory_name
            if directory_path.is_symlink():
                unmanaged.append(directory_path)
        for filename in sorted(filenames):
            file_path = base / filename
            if filename == ".DS_Store":
                continue
            if file_path not in expected:
                unmanaged.append(file_path)
    return sorted(set(managed)), sorted(set(unmanaged))


def check_supported_script(path: Path, *, sibling_dir: Path | None = None) -> None:
    """Reject unsupported extensions and known non-standalone local dependencies.

    ``sibling_dir`` is where sibling imports would have resolved (the original script's directory
    when ``path`` is a private copy); it defaults to ``path``'s own directory.
    """
    extension = path.suffix
    if extension not in SUPPORTED_EXTENSIONS:
        raise SnakemoltError(
            f"Unsupported script type {extension or '(none)'!r} for {path.name!r}; "
            f"supported standalone extensions are {', '.join(sorted(SUPPORTED_EXTENSIONS))}."
        )
    try:
        text = path.read_text(encoding="utf-8")
    except UnicodeDecodeError:
        raise SnakemoltError(f"Script {path.name!r} is not valid UTF-8 text and cannot be inspected for dependencies.") from None
    parent = sibling_dir if sibling_dir is not None else path.parent
    if extension == ".py":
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
    elif extension == ".R":
        for line_number, line in enumerate(text.splitlines(), 1):
            code = line.split("#", 1)[0]
            if _R_SOURCE_RE.search(code):
                raise SnakemoltError(
                    f"Script {path.name!r}:{line_number} calls source()/box::use() on a local file; "
                    "only standalone local scripts can be copied privately."
                )
    elif extension == ".sh":
        for line_number, line in enumerate(text.splitlines(), 1):
            stripped = line.strip()
            if stripped.startswith("#"):
                continue
            if _SH_SOURCE_RE.search(line):
                raise SnakemoltError(
                    f"Script {path.name!r}:{line_number} sources a helper or inspects its own directory; "
                    "only standalone local scripts can be copied privately."
                )


_R_CONFIG_RE = re.compile(r"snakemake@config((?:\s*(?:\[\[\s*[\"'][^\"']+[\"']\s*\]\]|\$[A-Za-z_.][\w.]*))+)")
_R_CONFIG_SEG_RE = re.compile(r"\[\[\s*[\"']([^\"']+)[\"']\s*\]\]|\$([A-Za-z_.][\w.]*)")
_SH_CONFIG_RE = re.compile(r"\$\{snakemake_config\[[\"']?([^\]\"'}]+)[\"']?\]\}")


def script_config_paths(data: bytes, extension: str) -> list[tuple[tuple[str, ...], int]]:
    """Config keys a script reads with literal keys: ``[(path, line)]`` (best effort, static).

    Python: ``snakemake.config["a"]["b"]`` and one-argument ``snakemake.config.get("a")``.
    R: ``snakemake@config[["a"]]`` / ``snakemake@config$a``. Bash: ``${snakemake_config[a]}``.
    """
    try:
        text = data.decode("utf-8")
    except UnicodeDecodeError:
        return []
    config_reads: list[tuple[tuple[str, ...], int]] = []
    if extension == ".py":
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
            current_node: ast.AST = node
            while True:
                parent_node = parents.get(id(current_node))
                if (
                    isinstance(parent_node, ast.Subscript)
                    and parent_node.value is current_node
                    and isinstance(parent_node.slice, ast.Constant)
                    and isinstance(parent_node.slice.value, str)
                ):
                    path.append(parent_node.slice.value)
                    current_node = parent_node
                    continue
                if (
                    isinstance(parent_node, ast.Attribute)
                    and parent_node.attr == "get"
                    and parent_node.value is current_node
                ):
                    call = parents.get(id(parent_node))
                    if (
                        isinstance(call, ast.Call)
                        and call.func is parent_node
                        and len(call.args) == 1
                        and not call.keywords
                        and isinstance(call.args[0], ast.Constant)
                        and isinstance(call.args[0].value, str)
                    ):
                        path.append(call.args[0].value)
                break
            if path:
                config_reads.append((tuple(path), node.lineno))
    elif extension == ".R":
        for line_number, line in enumerate(text.splitlines(), 1):
            code = line.split("#", 1)[0]
            for match in _R_CONFIG_RE.finditer(code):
                key_segments = [a or b for a, b in _R_CONFIG_SEG_RE.findall(match.group(1))]
                if key_segments:
                    config_reads.append((tuple(key_segments), line_number))
    elif extension == ".sh":
        for line_number, line in enumerate(text.splitlines(), 1):
            if line.strip().startswith("#"):
                continue
            for match in _SH_CONFIG_RE.finditer(line):
                config_reads.append(((match.group(1),), line_number))
    return config_reads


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
    line_index = 1
    in_triple: str | None = None
    while line_index < len(lines):
        raw = lines[line_index]
        if in_triple:
            if in_triple in raw:
                in_triple = None
            line_index += 1
            continue
        stripped = raw.strip()
        if not stripped or stripped.startswith("#"):
            line_index += 1
            continue
        indent = len(raw) - len(raw.lstrip())
        if indent <= header_indent:
            break
        if body_indent is None:
            body_indent = indent
        directive_match = _EXEC_DIRECTIVE_RE.match(raw)
        if directive_match:
            kind = directive_match.group("kind")
            rest = directive_match.group("rest")
            # Strip trailing inline comment outside quotes for single-line expr.
            expr_lines = [rest.strip()] if rest.strip() else []
            next_index = line_index + 1
            while next_index < len(lines):
                next_line = lines[next_index]
                stripped_next_line = next_line.strip()
                if not stripped_next_line or stripped_next_line.startswith("#"):
                    next_index += 1
                    continue
                if len(next_line) - len(next_line.lstrip()) <= indent:
                    break
                expr_lines.append(stripped_next_line)
                next_index += 1
            found.append((kind, "\n".join(expr_lines), indent, line_index + 1))
            line_index = next_index
            continue
        for quote_marker in ('"""', "'''"):
            if raw.count(quote_marker) % 2 == 1:
                in_triple = quote_marker
        line_index += 1
    if not found:
        return None, None, None
    scripts_found = [directive for directive in found if directive[0] == "script"]
    if len(scripts_found) > 1:
        return "script", None, "defines multiple 'script:' directives"
    if scripts_found:
        kind, expr, indent, _ = scripts_found[0]
        if body_indent is not None and indent != body_indent:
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
    uses_sm_path = False
    raw_str: str | None = None
    if isinstance(node, ast.Constant) and isinstance(node.value, str):
        raw_str = node.value
    elif (isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute)
          and node.func.attr == "path" and isinstance(node.func.value, ast.Name)
          and node.func.value.id == "SM" and len(node.args) == 1 and not node.keywords
          and isinstance(node.args[0], ast.Constant) and isinstance(node.args[0].value, str)):
        uses_sm_path = True
        raw_str = node.args[0].value
    else:
        return None, f"uses a dynamic or non-literal script expression {cleaned!r}"
    if "{" in raw_str or "}" in raw_str:
        return None, f"uses a dynamic wildcard/param script template {raw_str!r}"
    if _REMOTE_RE.match(raw_str):
        return None, f"uses a remote script URI {raw_str!r}"
    if raw_str.startswith("/"):
        return None, f"uses an absolute script path {raw_str!r} outside relative workflow layout"
    if uses_sm_path:
        joined = os.path.normpath(os.path.join("workflow", raw_str))
    else:
        joined = os.path.normpath(os.path.join(os.path.dirname(defining_rel), raw_str))
    posix = Path(joined).as_posix()
    if posix == ".." or posix.startswith("../"):
        return None, f"script path {raw_str!r} escapes the project root"
    return posix, None


def _module_files_in(text: str) -> dict[str, str]:
    """Map module name -> snakefile path (relative to workflow/) from a Snakefile."""
    module_files: dict[str, str] = {}
    current_module: str | None = None
    current_indent = 0
    for line in text.splitlines():
        stripped_line = line.strip()
        if not stripped_line or stripped_line.startswith("#"):
            continue
        indent = len(line) - len(line.lstrip())
        module_match = _MODULE_RE.match(line)
        if module_match:
            current_module = module_match.group("name")
            current_indent = indent
            continue
        if current_module is not None:
            if indent <= current_indent:
                current_module = None
            else:
                snakefile_match = _SNAKEFILE_RE.search(line)
                if snakefile_match:
                    module_files[current_module] = snakefile_match.group("path")
    return module_files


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
        workflow_dir = project.workflow_dir
        if workflow_dir.is_dir():
            for source_path in sorted(workflow_dir.rglob("*")):
                workflow_relative_path = source_path.relative_to(workflow_dir)
                if (
                    not source_path.is_file()
                    or any(part.startswith(".") for part in workflow_relative_path.parts)
                    or workflow_relative_path.parts[0] in ("profiles", "analysis_scripts")
                ):
                    continue
                if (
                    workflow_relative_path.parts[0] == "rules"
                    and len(workflow_relative_path.parts) == 2
                    and source_path.stem in analyses
                ):
                    continue
                if source_path.name == "Snakefile" or source_path.suffix in (".smk", ".snakefile"):
                    sources[source_path.relative_to(project.root).as_posix()] = source_path.read_text()

    imports: list[tuple[str, str, str | None]] = []  # (module_name, base_pattern, new_pattern)
    alias: dict[str, list[str]] = {}  # module_dir_name -> module names (one directory may back several)
    module_rules: dict[str, list[RuleScriptInfo]] = {}
    direct_rules: list[RuleScriptInfo] = []

    for rel, text in sorted(sources.items()):
        project_relative_path = Path(rel)
        if not project_relative_path.parts or project_relative_path.parts[0] != "workflow":
            continue
        workflow_relative_path = Path(*project_relative_path.parts[1:])
        is_module_file = workflow_relative_path.parts[0] == "modules" and len(workflow_relative_path.parts) > 2
        module_dir = workflow_relative_path.parts[1] if is_module_file else None
        if not is_module_file:
            for module_name, snakefile_path in _module_files_in(text).items():
                parts = Path(snakefile_path).parts
                if len(parts) > 1 and parts[0] == "modules":
                    names = alias.setdefault(parts[1], [])
                    if module_name not in names:
                        names.append(module_name)
        scanned = scan_text(text, rel)
        if not is_module_file:
            for use_rule in scanned.use_rules:
                if use_rule.module:
                    imports.append((use_rule.module, use_rule.base, use_rule.new))
        for rule in scanned.rules:
            rule_block = overrides.block_text(text, rule.line)
            exec_kind, expr, exec_error = _extract_exec_directive(rule_block)
            script_rel, script_error = (None, exec_error)
            if exec_kind == "script" and exec_error is None:
                script_rel, script_error = _parse_static_script_expr(expr or "", rel)
            info = RuleScriptInfo(
                name=rule.name,
                local_name=rule.name,
                rel=rel,
                line=rule.line,
                kind=rule.kind,
                fingerprint=overrides.fingerprint(rule_block),
                exec_kind=exec_kind,
                script_rel=script_rel,
                script_error=script_error,
            )
            if is_module_file and module_dir is not None:
                module_rules.setdefault(module_dir, []).append(info)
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
    for module_dir, module_rule_infos in sorted(module_rules.items()):
        for mod_name in alias.get(module_dir, [module_dir]):
            module_imports = [(import_pattern, n) for m, import_pattern, n in imports if m == mod_name]
            if not module_imports:
                continue
            for rule in module_rule_infos:
                for base_pat, new_pat in module_imports:
                    if base_pat == "*":
                        if not new_pat:
                            mapped = rule.local_name
                        elif "*" in new_pat:
                            mapped = new_pat.replace("*", rule.local_name)
                        else:
                            mapped = new_pat + rule.local_name
                        register(mapped, rule)
                    elif base_pat == rule.local_name:
                        if not new_pat:
                            mapped = rule.local_name
                        elif "*" in new_pat:
                            mapped = new_pat.replace("*", rule.local_name)
                        else:
                            mapped = new_pat
                        register(mapped, rule)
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
        for added_rule_name, _analysis, rules_path in override_plan.new_rules:
            if added_rule_name == root and rules_path.is_file():
                text = rules_path.read_text()
                line = override_plan.lines[added_rule_name]
                rule_block = overrides.block_text(text, line)
                exec_kind, expr, exec_error = _extract_exec_directive(rule_block)
                rel = project.rel(rules_path)
                script_rel, script_error = (None, exec_error)
                if exec_kind == "script" and exec_error is None:
                    script_rel, script_error = _parse_static_script_expr(expr or "", rel)
                return RuleScriptInfo(
                    name=added_rule_name,
                    local_name=added_rule_name,
                    rel=rel,
                    line=line,
                    kind="rule",
                    fingerprint=overrides.fingerprint(rule_block),
                    exec_kind=exec_kind,
                    script_rel=script_rel,
                    script_error=script_error,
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
    script_path = project.root / info.script_rel
    if not script_path.is_file():
        raise SnakemoltError(
            f"Script {info.script_rel!r} of rule {info.name!r} does not exist."
        )
    if not gitutil.in_tree(project.root, script_path):
        raise SnakemoltError(
            f"Script {info.script_rel!r} of rule {info.name!r} resolves outside the project root."
        )
    return script_path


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
            script_path = project.root / info.script_rel
            if overlay is not None and script_path in overlay:
                overlay_value = overlay[script_path]
                if overlay_value is not None:
                    data = overlay_value if isinstance(overlay_value, bytes) else overlay_value.encode("utf-8")
                    out[root] = {"path": info.script_rel, "owner": "shared", "sha256": sha256_bytes(data)}
            elif script_path.is_file() and gitutil.in_tree(project.root, script_path):
                out[root] = {
                    "path": info.script_rel,
                    "owner": "shared",
                    "sha256": sha256_bytes(script_path.read_bytes()),
                }
    bindings = resolve_bindings(project, resolved, overlay=overlay)
    for root, binding in bindings.items():
        out[root] = {
            "path": project.rel(binding.abs_path),
            "owner": binding.owner,
            "sha256": binding.sha256,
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
        script_evidence = None
        if info.exec_kind == "script" and info.script_rel:
            data: bytes | None = None
            if bytes_reader is not None:
                data = bytes_reader(info.script_rel)
            else:
                script_path = project.root / info.script_rel
                if script_path.is_file() and gitutil.in_tree(project.root, script_path):
                    data = script_path.read_bytes()
            if data is not None:
                script_evidence = {"path": info.script_rel, "sha256": sha256_bytes(data)}
        out[root] = {
            "file": info.rel,
            "fingerprint": info.fingerprint,
            "script": script_evidence,
        }
    return out


# --- lifecycle helpers --------------------------------------------------------------------


def file_stat(path: Path) -> dict:
    """``{"mode", "mtime_ns"}`` of ``path``, so a copy keeps both (Snakemake reruns on newer script mtimes)."""
    file_stat = path.stat()
    return {"mode": file_stat.st_mode & 0o777, "mtime_ns": file_stat.st_mtime_ns}


def freeze_script_changes(
    project: Project, name: str, resolved: Resolved,
) -> tuple[dict[Path, str | bytes], list[str], dict[Path, dict]]:
    """Materialize independent copies of inherited managed script bindings when freezing ``name``.

    Returns ``(writes, copied_rels, stats)``; ``stats`` maps each copy to its source's mode and mtime.
    """
    effective = resolve_bindings(project, resolved)
    if not effective:
        return {}, [], {}
    inherited = [binding for binding in effective.values() if binding.owner != name]
    if not inherited:
        return {}, [], {}
    own = load_manifest(project, name)
    entries = {r: binding_to_entry(binding) for r, binding in own.items()}
    writes: dict[Path, str | bytes] = {}
    copied: list[str] = []
    stats: dict[Path, dict] = {}
    for root, binding in sorted(effective.items()):
        if binding.owner == name:
            continue
        data = read_binding_bytes(project, binding)
        file_name = Path(binding.rel_path).name
        script_relative_path = f"{root}/{file_name}"
        destination_path = project.scripts_dir(name) / script_relative_path
        if os.path.lexists(destination_path) and destination_path not in writes:
            raise SnakemoltError(
                f"Cannot freeze {name}: destination {project.rel(destination_path)} already exists."
            )
        writes[destination_path] = data
        stats[destination_path] = file_stat(binding.abs_path)
        entries[root] = {
            "path": script_relative_path,
            "source_owner": binding.owner,
            "source_path": project.rel(binding.abs_path),
            "base_sha256": sha256_bytes(data),
            **({"base_rule": binding.base_rule} if binding.base_rule else {}),
        }
        copied.append(project.rel(binding.abs_path))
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
    for root, binding in sorted(effective.items()):
        if binding.owner != name:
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
        elif Path(info.script_rel).suffix != binding.abs_path.suffix:
            errors.append(
                f"script binding for {root!r}: extension {binding.abs_path.suffix!r} does not match "
                f"rule script extension {Path(info.script_rel).suffix!r}."
            )
        else:
            # The copy runs from its private directory: dependencies on files next to the
            # original script (added while editing the copy) would break at run time.
            try:
                check_supported_script(binding.abs_path, sibling_dir=(project.root / info.script_rel).parent)
            except SnakemoltError as e:
                errors.append(f"script binding for {root!r} ({project.rel(binding.abs_path)}): {e}")
    return errors


# --- runtime binding into Snakemake workflow ----------------------------------------------


def _make_script_runner(bound_abs: str, config: dict):
    import snakemake.script as snakemake_script
    from snakemake import common as snakemake_common

    def _run_bound_script(
        input, output, params, wildcards, threads, resources, log, rule,
        conda_env, container_img, singularity_args, use_singularity, env_modules,
        bench_record, jobid, is_shell, bench_iteration, cleanup_scripts,
        shadow_dir, edit_notebook, conda_base_path, basedir, sourcecache_path,
        runtime_sourcecache_path, runtime_paths, **kwargs,
    ):
        snakemake_script.script(
            bound_abs, basedir, input, output, params, wildcards, threads, resources, log,
            config, rule, conda_env, conda_base_path, container_img, singularity_args,
            env_modules, bench_record, jobid, bench_iteration, cleanup_scripts,
            shadow_dir, sourcecache_path, runtime_sourcecache_path, runtime_paths,
        )

    setattr(_run_bound_script, snakemake_common.RULEFUNC_CONTEXT_MARKER, True)
    return _run_bound_script


def _script_str(entry) -> str:
    if hasattr(entry, "get_path_or_uri"):
        return str(entry.get_path_or_uri(secret_free=True))
    return str(entry)


def apply_to_workflow(context) -> tuple[dict[str, Binding], dict[str, dict]]:
    """Apply effective managed script bindings to ``ctx.workflow`` before DAG construction.

    Returns ``(managed_bindings, effective_scripts)`` keyed by canonical rule name.
    """
    project: Project = context.project
    resolved: Resolved = context.resolved
    override_plan: overrides.OverridePlan = context.override_plan
    workflow = context.workflow

    bindings = resolve_bindings(project, resolved)
    compat_errors = check_supersedes_compat(override_plan, bindings, resolved)
    if compat_errors:
        raise SnakemoltError("\n".join(["Private script bindings cannot be used:", *("  " + e for e in compat_errors)]))

    registry = getattr(workflow, "_rules", None)
    if bindings and registry is None:
        raise SnakemoltError("This Snakemake version does not expose '_rules', required for private script bindings.")

    effective: dict[str, dict] = {}
    for root, binding in sorted(bindings.items()):
        versions = override_plan.versions.get(root, [])
        candidates = [version.name for version in reversed(versions)] + [root]
        active_name = next((rule_name for rule_name in candidates if rule_name in registry), None)
        if active_name is None:
            raise SnakemoltError(
                f"Private script binding for rule {root!r} (owned by {binding.owner}) does not match "
                "any active rule in the workflow."
            )
        rule = registry[active_name]
        original_script = getattr(rule, "script", None)
        if original_script is None or getattr(rule, "shellcmd", None) is not None or getattr(rule, "wrapper", None) is not None or getattr(rule, "notebook", None) is not None:
            raise SnakemoltError(
                f"Private script binding for rule {root!r}: active rule {active_name!r} is not a 'script:' rule."
            )
        original_script_path = _script_str(original_script)
        if "{" in original_script_path or "}" in original_script_path:
            raise SnakemoltError(
                f"Private script binding for rule {root!r}: active rule {active_name!r} has a dynamic script template {original_script_path!r}."
            )
        original_extension = Path(original_script_path).suffix
        if original_extension and original_extension != binding.abs_path.suffix:
            raise SnakemoltError(
                f"Private script binding for rule {root!r}: bound script {binding.rel_path!r} ({binding.abs_path.suffix}) "
                f"does not match rule {active_name!r} ({original_extension})."
            )
        bound_abs = str(binding.abs_path.resolve())
        original_run_func = getattr(rule, "run_func", None)
        rule_config = (
            getattr(original_run_func, "__globals__", None) or getattr(rule, "module_globals", None) or {}
        ).get("config", context.config)
        runner = _make_script_runner(bound_abs, rule_config)
        rule.script = bound_abs
        rule.run_func = runner
        rule_info = getattr(rule, "ruleinfo", None)
        if rule_info is not None:
            rule_info.script = bound_abs
            rule_info.func = runner
        effective[root] = {
            "path": project.rel(binding.abs_path),
            "owner": binding.owner,
            "sha256": binding.sha256,
        }

    # Also capture static local shared scripts for active rules without a managed binding.
    for rule in getattr(workflow, "rules", ()) or ():
        root = override_plan.root_of(rule.name)
        if root in effective:
            continue
        script_spec = getattr(rule, "script", None)
        if script_spec is None:
            continue
        script_text = _script_str(script_spec)
        if "{" in script_text or "}" in script_text or _REMOTE_RE.match(script_text):
            continue
        try:
            from snakemake.sourcecache import LocalSourceFile, infer_source_file

            rule_basedir = getattr(rule, "basedir", None)
            source_file = infer_source_file(
                script_text, infer_source_file(rule_basedir) if rule_basedir is not None else None
            )
            if not isinstance(source_file, LocalSourceFile):
                continue
            script_path = Path(source_file.get_path_or_uri(secret_free=True)).resolve()
            if not script_path.is_file():
                continue
            rel = project.rel(script_path) if gitutil.in_tree(project.root, script_path) else str(script_path)
            effective[root] = {
                "path": rel,
                "owner": "shared",
                "sha256": sha256_bytes(script_path.read_bytes()),
            }
        except Exception:
            continue
    return bindings, dict(sorted(effective.items()))
