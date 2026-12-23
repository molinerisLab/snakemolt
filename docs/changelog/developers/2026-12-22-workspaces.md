# Workspaces replace managed variants

Design: [decisions.md](../../design/decisions.md#workspaces-2026-12-22).

- New `workspaces.py` (`add`, `find_all`, `keep`, `remove`), `input_links.py` (links to inputs that Git ignores, `[workspace] link`) and `save.py`. Commands: `snakemolt save` and `snakemolt workspace add|list|keep|remove`.
- Removed: `variants.py`, `derive --worktree`, the `shared-results` case of `Project.workdir`, and the lookup of an analysis in another checkout by `run` and `check`.
- `gitutil.require_usable_checkout` replaces the direct calls to `refuse_submodules`. It also refuses a linked checkout that Git no longer connects to its project, and one made by `derive --worktree`. `checks.check_submodules` is now `check_checkout`, and also reports unfinished workspaces.
- `gitutil.run_shown` prints a Git command before running it. Use it for every command that changes the repository.
- `reuse._input_problem`: an input without a recorded checksum is compared with the source's input instead of being rejected.
- `lifecycle.worktree_notes` (was `_worktree_notes`) links missing inputs in a workspace. Other linked checkouts still get only a hint.
- `workspace keep` and `remove` enter a `Transaction` only for its lock and for recovery. Do not register a workspace's working directories as stages: a rollback deletes them.
- Fault points for tests: `workspace-before-marker`, `keep-after-merge`, `keep-after-set-aside:<analysis>`, `keep-after-move:<analysis>`.
- The command form asks for required options and for the arguments of a command's action. The menu computes its minimum size from the number of commands.
