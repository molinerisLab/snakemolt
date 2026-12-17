"""Command-line interface: ``snakemolt <command>``."""

from __future__ import annotations

import argparse
import shlex
import subprocess
import sys
from pathlib import Path

from . import __version__
from .errors import SnakemoltError
from .project import Project


def _project(args) -> Project:
    return Project.find(getattr(args, "project", None))


def _report(project: Project | None, outcome) -> None:
    print(outcome.message)
    for n in outcome.notes:
        print(n)
    if project is not None and any(Path(c).suffix == ".smk" for c in outcome.changed):
        from .docs import check as docs_check

        try:
            if docs_check(project).stale:
                print("docs/reference/ is now out of date: run 'snakemolt docs build' and commit it "
                      "(CI's 'snakemolt docs check' fails until you do).")
        except Exception:
            pass
    if project is not None:
        s = outcome.suggestion(project)
        if s:
            print(f"\nSuggested commit (snakemolt never commits):\n  {s}")


# --- commands --------------------------------------------------------------------------


def cmd_init(args):
    from .lifecycle import init

    out = init(Path(args.directory), example=args.example, name=args.name)
    print(out.message)
    for n in out.notes:
        print(n)
    print(f"\nNext:\n  cd {args.directory}\n  git add -A && git commit -m 'Snakemolt project skeleton'")
    print("  snakemolt new <analysis>")


def cmd_new(args):
    from .lifecycle import new

    p = _project(args)
    _report(p, new(p, args.name))


def _resolve_reuse_source(args, project: Project) -> Project | None:
    if not args.method and (args.source is not None or args.dry_run):
        raise SnakemoltError("--from and --dry-run require --reuse-results, --copy or --hardlink.")
    if args.source is None:
        if args.command == "restore" and args.method:
            from . import gitutil

            main_worktree = gitutil.main_worktree(project.root)
            hint = f" Try --from {shlex.quote(str(main_worktree))}." if main_worktree else ""
            raise SnakemoltError("Restoring results requires --from DIR." + hint)
        return None
    if not args.source.is_dir():
        raise SnakemoltError(f"--from {args.source} is not a directory.")
    source = Project.find(args.source)
    if source.root.samefile(project.root):
        if args.command == "restore":
            raise SnakemoltError("restore --from requires a different checkout.")
        return None
    return source


def cmd_restore(args):
    from .lifecycle import restore

    project = _project(args)
    source = _resolve_reuse_source(args, project)
    _report(
        project,
        restore(
            project, args.analyses or None, method=args.method, source_project=source, dry_run=args.dry_run
        ),
    )


def cmd_derive(args):
    from .lifecycle import derive
    from .naming import check_name
    from .reuse import make_reuse, report

    project = _project(args)
    if args.worktree:
        from .variants import derive_worktree

        if args.source is not None or args.method == "hardlink":
            raise SnakemoltError("--worktree seeds from the parent using --reuse-results or --copy only.")
        destination, outcome = derive_worktree(project, args.parent, args.child, args.method, args.dry_run)
        _report(destination, outcome)
        return
    source = _resolve_reuse_source(args, project)
    if args.dry_run:
        check_name(args.parent)
        check_name(args.child)
        print(report(project, args.parent, args.method, source, args.child))
        return
    reuse = make_reuse(args.method, source) if args.method else None
    _report(project, derive(project, args.parent, args.child, reuse=reuse))


_SHORT_BOOL_FLAGS = frozenset("fFklnptaDSv")


def _check_run_args(extra: list[str]) -> None:
    """Refuse Snakemake flags that would redirect 'snakemolt run <A>' to another analysis or Snakefile."""
    for arg in extra:
        if arg == "--":
            break
        bad = None
        if arg in ("-d", "--directory", "-s", "--snakefile"):
            bad = arg
        elif arg.startswith("--"):
            opt = arg.split("=", 1)[0]
            if len(opt) >= 4 and ("--directory".startswith(opt) or "--snakefile".startswith(opt)):
                bad = opt
        elif arg.startswith("-") and len(arg) > 1:
            for ch in arg[1:]:
                if ch in ("d", "s"):
                    bad = f"-{ch}"
                    break
                if ch not in _SHORT_BOOL_FLAGS:
                    break
        if bad is not None:
            raise SnakemoltError(
                f"'snakemolt run' sets --snakefile and --directory for the chosen analysis; "
                f"do not pass {bad!r}."
            )


def cmd_run(args):
    project = _project(args)
    from .variants import checkout_for

    project = checkout_for(project, args.analysis)
    workdir = project.workdir(args.analysis)
    if not project.exists(args.analysis):
        raise SnakemoltError(f"Analysis {args.analysis!r} does not exist.")
    if not workdir.is_dir():
        raise SnakemoltError(f"results/{args.analysis} does not exist (a clone has no results/): "
                             f"create it with 'snakemolt restore {args.analysis}'.")
    _check_run_args(args.snakemake_args)
    snakemake_command = [
        sys.executable,
        "-m",
        "snakemake",
        "--snakefile",
        str(project.workflow_dir / "Snakefile"),
        "--directory",
        str(workdir),
        *args.snakemake_args,
    ]
    return subprocess.call(snakemake_command)


def cmd_show_config(args):
    from .inspection import show_config

    p = _project(args)
    sys.stdout.write(show_config(p, args.analysis, origins=not args.plain))


def cmd_tree(args):
    from .inspection import tree

    sys.stdout.write(tree(_project(args)))


def cmd_freeze(args):
    from .lifecycle import freeze

    p = _project(args)
    _report(p, freeze(p, args.analysis))


def cmd_promote(args):
    from .promote import promote

    p = _project(args)
    has_selectors = bool(args.config or args.rule or args.script)
    if args.to is not None and not has_selectors:
        raise SnakemoltError(
            "--to requires at least one selector (--config, --rule, or --script). "
            "Refusing to run full promotion with --to; omit --to for full promotion into the immediate parent."
        )
    if has_selectors:
        if args.accept_conflicts:
            raise SnakemoltError(
                "--accept-conflicts is not supported in selective promotion mode; resolve conflicts explicitly."
            )
        from .selective import build_request, promote_selective

        req = build_request(
            args.analysis,
            target=args.to,
            configs=args.config or (),
            rules=args.rule or (),
            scripts=args.script or (),
        )
        out, rc = promote_selective(p, req, apply=not args.preview)
        _report(p, out)
        return rc
    out = promote(p, args.analysis, apply=not args.preview, accept_conflicts=args.accept_conflicts)
    _report(p, out)


def cmd_delete(args):
    from .lifecycle import delete

    p = _project(args)
    _report(p, delete(p, args.analysis, workdir=args.workdir))


def cmd_override(args):
    from .lifecycle import override

    p = _project(args)
    _report(p, override(p, args.analysis, args.rule, script=args.script))


def cmd_check(args):
    from .checks import check

    from .checks import errors

    p = _project(args)
    problems = check(p)
    for pr in problems:
        print(pr)
    bad = errors(problems)
    if bad:
        print(f"\n{len(bad)} error(s), {len(problems) - len(bad)} warning(s).")
        return 1
    if problems:
        print(f"\n{len(problems)} warning(s).")
    print("All analyses resolve, validate and agree with their lineage.")
    return 0


def cmd_diff(args):
    from .diff import diff

    p = _project(args)
    sys.stdout.write(diff(p, args.a, args.b, recorded=args.recorded))


def cmd_trace(args):
    from .diff import trace

    p = _project(args)
    sys.stdout.write(trace(p, args.path))


def cmd_docs(args):
    from .docs import REFERENCE, build, check as docs_check

    p = _project(args)
    rep = build(p) if args.docs_command == "build" else docs_check(p)
    for f in rep.findings:
        print(f)
    if args.docs_command == "build":
        changed = len(rep.written) + len(rep.removed)
        print(f"{REFERENCE}: {len(rep.pages)} pages, {changed} written or removed.")
    else:
        for s in rep.stale:
            print(f"stale: {s}")
        if rep.stale:
            print("Run 'snakemolt docs build' and commit docs/reference/.")
    bad = len(rep.errors) + len(rep.stale)
    if bad:
        return 1
    if args.docs_command == "check":
        print("The generated reference is up to date.")
    return 0


# --- parser ----------------------------------------------------------------------------


def _add_reuse_options(command: argparse.ArgumentParser) -> None:
    reuse_methods = command.add_mutually_exclusive_group()
    reuse_methods.add_argument(
        "--reuse-results",
        dest="method",
        action="store_const",
        const="reflink",
        help="reuse eligible results by copy-on-write reflink",
    )
    reuse_methods.add_argument(
        "--copy",
        dest="method",
        action="store_const",
        const="copy",
        help="reuse results by independent full copy",
    )
    reuse_methods.add_argument(
        "--hardlink",
        dest="method",
        action="store_const",
        const="hardlink",
        help="share files by hard link (WARNING: in-place writes change both checkouts)",
    )
    command.add_argument(
        "--from",
        dest="source",
        type=Path,
        metavar="DIR",
        help="source project for result reuse (required for restore with a reuse mode)",
    )
    command.add_argument("--dry-run", action="store_true", help="with a reuse mode: preview the transfer")


def parser() -> argparse.ArgumentParser:
    ap = argparse.ArgumentParser(prog="snakemolt", description="Manage the analyses of a Snakemolt project.")
    ap.add_argument("--version", action="version", version=f"snakemolt {__version__}")
    ap.add_argument("-C", "--project", metavar="DIR", help="project directory (default: search upwards from here)")
    sub = ap.add_subparsers(dest="command", required=True, metavar="COMMAND")

    s = sub.add_parser("init", help="create a project skeleton")
    s.add_argument("directory")
    s.add_argument("--example", action="store_true", help="include a small example workflow")
    s.add_argument("--name", help="project name (default: the directory name)")
    s.set_defaults(func=cmd_init)

    s = sub.add_parser("new", help="create an analysis over config/defaults.yaml")
    s.add_argument("name")
    s.set_defaults(func=cmd_new)

    s = sub.add_parser("restore", help="create missing working directories of tracked analyses (e.g. after a clone)")
    s.add_argument("analyses", nargs="*", help="default: every analysis")
    _add_reuse_options(s)
    s.set_defaults(func=cmd_restore)

    s = sub.add_parser("derive", help="create a live child analysis")
    s.add_argument("parent")
    s.add_argument("child")
    s.add_argument("--worktree", action="store_true", help="isolate the child on a new Git branch")
    _add_reuse_options(s)
    s.set_defaults(func=cmd_derive)

    s = sub.add_parser("run", help="run Snakemake for an analysis (extra arguments go to Snakemake)")
    s.add_argument("analysis")
    s.add_argument("snakemake_args", nargs=argparse.REMAINDER)
    s.set_defaults(func=cmd_run)

    s = sub.add_parser("show-config", help="effective configuration and the origin of each value")
    s.add_argument("analysis")
    s.add_argument("--plain", action="store_true", help="omit origins")
    s.set_defaults(func=cmd_show_config)

    s = sub.add_parser("tree", help="lineage of all analyses")
    s.set_defaults(func=cmd_tree)

    s = sub.add_parser("freeze", help="detach an analysis from live inheritance")
    s.add_argument("analysis")
    s.set_defaults(func=cmd_freeze)

    s = sub.add_parser(
        "promote",
        help="promote changes into an ancestor (full: immediate parent and freezes child; selective: --config/--rule/--script keeps source live)",
        description=(
            "Without selectors, performs FULL promotion into the immediate parent and freezes the child.\n"
            "With one or more of --config, --rule, or --script, performs SELECTIVE promotion into --to\n"
            "(default: immediate parent) while keeping the source live and leaving unselected experiments\n"
            "private. Direct edits to workflow/ shared files and config/defaults.yaml remain project-wide;\n"
            "promotion never modifies shared files, run records, or outputs."
        ),
        formatter_class=argparse.RawDescriptionHelpFormatter,
    )
    s.add_argument("analysis")
    s.add_argument("--to", metavar="ANCESTOR",
                   help="target strict live ancestor (selective mode only; default: immediate parent)")
    s.add_argument("--config", action="append", metavar="POINTER",
                   help="select one owned config value by JSON Pointer (repeatable; scalar, null, or whole list)")
    s.add_argument("--rule", action="append", metavar="RULE",
                   help="select one whole owned rule override (canonical root) or added rule (repeatable)")
    s.add_argument("--script", action="append", metavar="RULE",
                   help="select one owned private managed script by canonical rule name (repeatable)")
    s.add_argument("--preview", action="store_true",
                   help="show what would change without writing files (exits nonzero for blocked selective plans)")
    s.add_argument("--accept-conflicts", action="store_true",
                   help="full promotion only: take the child's value where the parent also changed a key since "
                        "derivation, and proceed despite competing overrides in descendants")
    s.set_defaults(func=cmd_promote)

    s = sub.add_parser("delete", help="delete an analysis that has no live children")
    s.add_argument("analysis")
    s.add_argument("--workdir", action="store_true", help="also remove results/<analysis>/")
    s.set_defaults(func=cmd_delete)

    s = sub.add_parser("override", help="add a private rule override stub or copy a rule's script privately")
    s.add_argument("analysis")
    s.add_argument("rule")
    s.add_argument("--script", action="store_true",
                   help="copy the rule's effective local script into workflow/analysis_scripts/<analysis>/ "
                        "without modifying the shared script")
    s.set_defaults(func=cmd_override)

    s = sub.add_parser("check", help="resolve, validate and lint every analysis")
    s.set_defaults(func=cmd_check)

    s = sub.add_parser("diff", help="compare two analyses, or the runs that produced two outputs")
    s.add_argument("a")
    s.add_argument("b")
    s.add_argument("--recorded", action="store_true", help="compare the last recorded runs")
    s.set_defaults(func=cmd_diff)

    s = sub.add_parser("trace", help="which run wrote an output")
    s.add_argument("path")
    s.set_defaults(func=cmd_trace)

    s = sub.add_parser("docs", help="generated reference documentation")
    s.add_argument("docs_command", choices=["build", "check"])
    s.set_defaults(func=cmd_docs)
    return ap


def main(argv=None) -> int:
    args = parser().parse_args(argv)
    try:
        rc = args.func(args)
    except SnakemoltError as e:
        print(f"snakemolt: {e}", file=sys.stderr)
        return 2
    except KeyboardInterrupt:
        return 130
    return int(rc or 0)


if __name__ == "__main__":
    sys.exit(main())
