# Try changes in a workspace

A direct edit to a shared script, rule or module reaches every analysis. You can now try such an edit in a **workspace** first: a second copy of the project, inside the project folder, with its own results. You need no Git commands.

```bash
snakemolt workspace add trial base      # a copy in worktrees/trial, with the results of base
cd worktrees/trial
# edit, then use the usual commands
snakemolt save -m "Trim adapters"
snakemolt run base -c8
cd ../..
snakemolt workspace keep trial --replace              # bring the change and the new results back
snakemolt workspace remove trial --discard-results    # delete the copy and the old results in it
```

- Only the steps that depend on your edit run again. Large inputs in `data/` that Git ignores are shared, not copied.
- Your results are safe: `keep` never overwrites existing results or replaces them with those of a failed run, and `remove` stops if something exists only in the workspace. Add `--replace` or `--discard-results` when that is what you want.
- `snakemolt tree` and `snakemolt workspace list` show your workspaces and what is left to keep.
- `snakemolt save -m "..."` commits every change, in any project. It lists the files first, and stops if one does not belong in Git, such as a file above 10 MB.

See [Try a change in a workspace](../../tutorial/09-restore.md#try-a-change-in-a-workspace).

## Other changes

- `snakemolt derive --worktree` is gone: use a workspace. In a checkout that it made, Snakemolt now stops and explains how to bring the work back. Its results are already in the main project.
- Results made from inputs above 1 MB can now be reused in another checkout. Before, they were always left behind.
- In a workspace or Git worktree that lost its connection to the project, because a folder was moved or copied, Snakemolt now stops and says how to repair it. Before, runs there recorded no commit, or commits went into the original project.
- The command menu has two more commands and needs a window of at least 70x22. The logo appears from 26 rows.
