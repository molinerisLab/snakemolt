"""Command-line interface: ``snakemolt <command>``."""

from __future__ import annotations

import argparse
import os
import shlex
import subprocess
import sys
from pathlib import Path

from . import __version__
from .errors import SnakemoltError
from .guide import add_guides, command_parsers
from .project import Project
from .txn import interrupted_operations


def _find_project(args) -> Project:
    return Project.find(getattr(args, "project", None))


def _print_outcome(project: Project | None, outcome) -> None:
    print(outcome.message)
    for note in outcome.notes:
        print(note)
    if project is not None and any(Path(changed_path).suffix == ".smk" for changed_path in outcome.changed):
        from .docs import check as docs_check

        try:
            if docs_check(project).stale:
                print("docs/reference/ is now out of date: run 'snakemolt docs build' and commit it "
                      "(CI's 'snakemolt docs check' fails until you do).")
        except Exception:
            pass
    if project is not None:
        commit_suggestion = outcome.suggestion(project)
        if commit_suggestion:
            print(f"\nSuggested commit (or 'snakemolt save -m MESSAGE' to commit every change):\n  {commit_suggestion}")


# --- commands --------------------------------------------------------------------------


def cmd_init(args):
    from .lifecycle import init

    outcome = init(Path(args.directory), example=args.example, name=args.name)
    print(outcome.message)
    for note in outcome.notes:
        print(note)
    print(f"\nNext:\n  cd {args.directory}\n  git add -A && git commit -m 'Snakemolt project skeleton'")
    print("  snakemolt new <analysis>")


def cmd_new(args):
    from .lifecycle import new

    project = _find_project(args)
    _print_outcome(project, new(project, args.name))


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

    project = _find_project(args)
    source = _resolve_reuse_source(args, project)
    _print_outcome(
        project,
        restore(
            project, args.analyses or None, method=args.method, source_project=source, dry_run=args.dry_run
        ),
    )


def cmd_derive(args):
    from .lifecycle import derive
    from .naming import check_name
    from .reuse import make_reuse, report

    project = _find_project(args)
    source = _resolve_reuse_source(args, project)
    if args.dry_run:
        check_name(args.parent)
        check_name(args.child)
        print(report(project, args.parent, args.method, source, args.child))
        return
    reuse = make_reuse(args.method, source) if args.method else None
    _print_outcome(project, derive(project, args.parent, args.child, reuse=reuse))


_SNAKEMAKE_SHORT_BOOLEAN_FLAGS = frozenset("fFklnptaDSv")


def _check_run_args(extra: list[str]) -> None:
    """Refuse Snakemake flags that would redirect 'snakemolt run <A>' to another analysis or Snakefile."""
    for arg in extra:
        if arg == "--":
            break
        blocked_option = None
        if arg in ("-d", "--directory", "-s", "--snakefile"):
            blocked_option = arg
        elif arg.startswith("--"):
            option = arg.split("=", 1)[0]
            if len(option) >= 4 and ("--directory".startswith(option) or "--snakefile".startswith(option)):
                blocked_option = option
        elif arg.startswith("-") and len(arg) > 1:
            for flag in arg[1:]:
                if flag in ("d", "s"):
                    blocked_option = f"-{flag}"
                    break
                if flag not in _SNAKEMAKE_SHORT_BOOLEAN_FLAGS:
                    break
        if blocked_option is not None:
            raise SnakemoltError(
                f"'snakemolt run' sets --snakefile and --directory for the chosen analysis; "
                f"do not pass {blocked_option!r}."
            )


def cmd_run(args):
    project = _find_project(args)
    workdir = project.workdir(args.analysis)
    if not project.exists(args.analysis):
        raise SnakemoltError(f"Analysis {args.analysis!r} does not exist.")
    interrupted = interrupted_operations(project)
    if interrupted:
        raise SnakemoltError("\n".join(interrupted))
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

    project = _find_project(args)
    sys.stdout.write(show_config(project, args.analysis, origins=not args.plain))


def cmd_tree(args):
    from .input_links import main_project
    from .inspection import tree
    from .workspaces import describe_all

    project = _find_project(args)
    for message in interrupted_operations(project):
        print(f"snakemolt: {message}", file=sys.stderr)
    main = main_project(project)
    if main is not None:
        print(f"Workspace {project.root.name} of {main.root}")
    workspaces = describe_all(project)
    sys.stdout.write(tree(project) + (f"\n{workspaces}" if workspaces else ""))


def cmd_freeze(args):
    from .lifecycle import freeze

    project = _find_project(args)
    _print_outcome(project, freeze(project, args.analysis))


def cmd_promote(args):
    from .promote import promote

    project = _find_project(args)
    if args.to is not None and not args.config:
        raise SnakemoltError(
            "--to requires at least one --config selector. "
            "Refusing to run full promotion with --to; omit --to for full promotion into the immediate parent."
        )
    if args.config:
        if args.accept_conflicts:
            raise SnakemoltError(
                "--accept-conflicts is not supported in selective promotion mode; resolve conflicts explicitly."
            )
        from .selective import build_request, promote_selective

        promotion_request = build_request(args.analysis, target=args.to, configs=args.config)
        outcome, exit_code = promote_selective(project, promotion_request, apply=not args.preview)
        _print_outcome(project, outcome)
        return exit_code
    outcome = promote(project, args.analysis, apply=not args.preview, accept_conflicts=args.accept_conflicts)
    _print_outcome(project, outcome)


def cmd_delete(args):
    from .lifecycle import delete

    project = _find_project(args)
    _print_outcome(project, delete(project, args.analysis, workdir=args.workdir))


def cmd_override(args):
    from .lifecycle import override

    project = _find_project(args)
    _print_outcome(project, override(project, args.analysis, args.rule, script=args.script))


def cmd_workspace_add(args):
    from .workspaces import add

    _print_outcome(None, add(_find_project(args), args.name, args.analyses, args.method, args.dry_run))


def cmd_workspace_list(args):
    from .workspaces import describe_all, require_main

    project = _find_project(args)
    require_main(project)
    sys.stdout.write(
        describe_all(project) or "No workspaces yet: create one with 'snakemolt workspace add NAME'.\n"
    )


def cmd_workspace_keep(args):
    from .workspaces import keep

    project = _find_project(args)
    _print_outcome(project, keep(project, args.workspace, args.replace, args.dry_run))


def cmd_workspace_remove(args):
    from .workspaces import remove

    _print_outcome(None, remove(_find_project(args), args.workspace, args.discard_results))


def cmd_save(args):
    from .save import save

    project = _find_project(args)
    _print_outcome(project, save(project, args.message, allow_large=args.allow_large, dry_run=args.dry_run))


def cmd_check(args):
    from .checks import check

    from .checks import errors

    project = _find_project(args)
    problems = check(project)
    for problem in problems:
        print(problem)
    validation_errors = errors(problems)
    if validation_errors:
        print(f"\n{len(validation_errors)} error(s), {len(problems) - len(validation_errors)} warning(s).")
        return 1
    if problems:
        print(f"\n{len(problems)} warning(s).")
    print("All analyses resolve, validate and agree with their lineage.")
    return 0


def cmd_diff(args):
    from .diff import diff

    project = _find_project(args)
    sys.stdout.write(diff(project, args.a, args.b, recorded=args.recorded))


def cmd_trace(args):
    from .diff import trace

    project = _find_project(args)
    sys.stdout.write(trace(project, args.path))


def cmd_docs(args):
    from .docs import REFERENCE, build, check as docs_check

    project = _find_project(args)
    docs_report = build(project) if args.docs_command == "build" else docs_check(project)
    for finding in docs_report.findings:
        print(finding)
    if args.docs_command == "build":
        changed = len(docs_report.written) + len(docs_report.removed)
        print(f"{REFERENCE}: {len(docs_report.pages)} pages, {changed} written or removed.")
    else:
        for stale_page in docs_report.stale:
            print(f"stale: {stale_page}")
        if docs_report.stale:
            print("Run 'snakemolt docs build' and commit docs/reference/.")
    issue_count = len(docs_report.errors) + len(docs_report.stale)
    if issue_count:
        return 1
    if args.docs_command == "check":
        print("The generated reference is up to date.")
    return 0


# --- parser ----------------------------------------------------------------------------


def _add_reuse_modes(command: argparse.ArgumentParser) -> None:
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


def _add_reuse_options(command: argparse.ArgumentParser) -> None:
    _add_reuse_modes(command)
    command.add_argument(
        "--from",
        dest="source",
        type=Path,
        metavar="DIR",
        help="source project for result reuse (required for restore with a reuse mode)",
    )
    command.add_argument("--dry-run", action="store_true", help="with a reuse mode: preview the transfer")


def parser() -> argparse.ArgumentParser:
    root_parser = argparse.ArgumentParser(
        prog="snakemolt", description="Manage the analyses of a Snakemolt project."
    )
    root_parser.add_argument("--version", action="version", version=f"snakemolt {__version__}")
    root_parser.add_argument(
        "-C", "--project", metavar="DIR", help="project directory (default: search upwards from here)"
    )
    commands = root_parser.add_subparsers(dest="command", required=False, metavar="COMMAND")

    command = commands.add_parser("init", help="create a project skeleton")
    command.add_argument("directory", help="folder to create")
    command.add_argument("--example", action="store_true", help="include a small example workflow")
    command.add_argument("--name", help="project name (default: the directory name)")
    command.set_defaults(func=cmd_init)

    command = commands.add_parser("new", help="create an analysis over config/defaults.yaml")
    command.add_argument("name", help="name of the new analysis")
    command.set_defaults(func=cmd_new)

    command = commands.add_parser(
        "restore", help="create missing working directories of tracked analyses (e.g. after a clone)"
    )
    command.add_argument("analyses", nargs="*", help="analyses to restore (default: every analysis)")
    _add_reuse_options(command)
    command.set_defaults(func=cmd_restore)

    command = commands.add_parser("derive", help="create a live child analysis")
    command.add_argument("parent", help="analysis to start from")
    command.add_argument("child", help="name of the new analysis")
    _add_reuse_options(command)
    command.set_defaults(func=cmd_derive)

    command = commands.add_parser("run", help="run Snakemake for an analysis (extra arguments go to Snakemake)")
    command.add_argument("analysis", help="analysis to run")
    command.add_argument(
        "snakemake_args",
        nargs=argparse.REMAINDER,
        help="Snakemake options, such as -c8 for eight cores or -n for a dry run",
    )
    command.set_defaults(func=cmd_run)

    command = commands.add_parser("show-config", help="effective configuration and the origin of each value")
    command.add_argument("analysis", help="analysis to show")
    command.add_argument("--plain", action="store_true", help="omit origins")
    command.set_defaults(func=cmd_show_config)

    command = commands.add_parser("tree", help="lineage of all analyses")
    command.set_defaults(func=cmd_tree)

    command = commands.add_parser("freeze", help="detach an analysis from live inheritance")
    command.add_argument("analysis", help="analysis to freeze")
    command.set_defaults(func=cmd_freeze)

    command = commands.add_parser(
        "promote",
        help="promote changes into an ancestor (full: immediate parent and freezes child; selective: --config keeps source live)",
    )
    command.add_argument("analysis", help="analysis whose changes move up")
    command.add_argument(
        "--to",
        metavar="ANCESTOR",
        help="target strict live ancestor (selective mode only; default: immediate parent)",
    )
    command.add_argument(
        "--config",
        action="append",
        metavar="POINTER",
        help="select one owned config value by JSON Pointer (repeatable; scalar, null, or whole list)",
    )
    command.add_argument(
        "--preview",
        action="store_true",
        help="show what would change without writing files (exits nonzero for blocked selective plans)",
    )
    command.add_argument(
        "--accept-conflicts",
        action="store_true",
        help="full promotion only: take the child's value where the parent also changed a key since "
        "derivation, and proceed despite competing overrides in descendants",
    )
    command.set_defaults(func=cmd_promote)

    command = commands.add_parser("delete", help="delete an analysis that has no live children")
    command.add_argument("analysis", help="analysis to delete")
    command.add_argument("--workdir", action="store_true", help="also remove results/<analysis>/")
    command.set_defaults(func=cmd_delete)

    command = commands.add_parser(
        "override", help="add a private rule override stub or copy a rule's script privately"
    )
    command.add_argument("analysis", help="analysis that gets its own version")
    command.add_argument("rule", help="shared rule to change")
    command.add_argument(
        "--script",
        action="store_true",
        help="copy the rule's effective local script into workflow/analysis_scripts/<analysis>/ "
        "without modifying the shared script",
    )
    command.set_defaults(func=cmd_override)

    command = commands.add_parser("workspace", help="try a change to shared code in a second copy of the project")
    actions = command.add_subparsers(
        dest="action", required=True, metavar="ACTION", help="what to do with a workspace"
    )
    action = actions.add_parser("add", help="create a workspace, or bring one back from its branch")
    action.add_argument("name", help="name of the workspace")
    action.add_argument("analyses", nargs="*", help="analyses whose results to bring along (default: none)")
    _add_reuse_modes(action)
    action.add_argument("--dry-run", action="store_true", help="only show what would be created")
    action.set_defaults(func=cmd_workspace_add)
    action = actions.add_parser("list", help="show the workspaces and what is left to keep")
    action.set_defaults(func=cmd_workspace_list)
    action = actions.add_parser("keep", help="bring a workspace's commits and new results into the main project")
    action.add_argument("workspace", help="workspace to keep")
    action.add_argument(
        "--replace", action="store_true", help="put its results in the place of existing ones, which are set aside"
    )
    action.add_argument("--dry-run", action="store_true", help="only show what would be brought")
    action.set_defaults(func=cmd_workspace_keep)
    action = actions.add_parser("remove", help="delete a workspace, after checking that nothing gets lost")
    action.add_argument("workspace", help="workspace to remove")
    action.add_argument(
        "--discard-results", action="store_true", help="also delete results and ignored files that exist only there"
    )
    action.set_defaults(func=cmd_workspace_remove)

    command = commands.add_parser("save", help="commit every change with Git")
    command.add_argument("-m", "--message", required=True, help="what you changed, in a few words")
    command.add_argument(
        "--allow-large", action="store_true", help="also save files larger than 10 MB (Git keeps them forever)"
    )
    command.add_argument("--dry-run", action="store_true", help="only list what would be saved")
    command.set_defaults(func=cmd_save)

    command = commands.add_parser("check", help="resolve, validate and lint every analysis")
    command.set_defaults(func=cmd_check)

    command = commands.add_parser("diff", help="compare two analyses, or the runs that produced two outputs")
    command.add_argument("a", help="first analysis or output file")
    command.add_argument("b", help="second analysis or output file")
    command.add_argument("--recorded", action="store_true", help="compare the last recorded runs")
    command.set_defaults(func=cmd_diff)

    command = commands.add_parser("trace", help="which run wrote an output")
    command.add_argument("path", help="output file")
    command.set_defaults(func=cmd_trace)

    command = commands.add_parser("docs", help="generated reference documentation")
    command.add_argument(
        "docs_command", choices=["build", "check"], help="build the pages, or check that they are up to date"
    )
    command.set_defaults(func=cmd_docs)
    add_guides(root_parser)
    return root_parser


def _run_from_menu(root_parser: argparse.ArgumentParser, project_option: str | None) -> int:
    """Choose a command in the menu, ask for what it needs and run it as if it had been typed."""
    # Imported here because the questions load readline, which typed commands do not need.
    from . import menu
    from .command_form import ask_command

    if not menu.can_show_menu():
        root_parser.error("the following arguments are required: COMMAND")
    try:
        project = Project.find(project_option)
    except SnakemoltError:
        if project_option is not None:
            raise
        project = None

    commands = command_parsers(root_parser)
    unavailable = menu.unavailable_commands(commands, project)
    global_options = [] if project_option is None else ["-C", project_option]
    selected = "init" if project is None else "new"
    while True:
        selected = menu.pick_command(commands, selected, unavailable)
        if selected is None:
            return 0
        arguments = ask_command(root_parser, selected, project, global_options)
        if arguments is not None:
            # readline, loaded by the questions, sets these: the command must not inherit a fixed size.
            for name in ("LINES", "COLUMNS"):
                if name not in os.environ:
                    os.unsetenv(name)
            return main(arguments)


def main(argv=None) -> int:
    root_parser = parser()
    args = root_parser.parse_args(argv)
    try:
        if args.command is None:
            exit_code = _run_from_menu(root_parser, args.project)
        else:
            exit_code = args.func(args)
    except SnakemoltError as e:
        print(f"snakemolt: {e}", file=sys.stderr)
        return 2
    except KeyboardInterrupt:
        return 130
    return int(exit_code or 0)


if __name__ == "__main__":
    sys.exit(main())
