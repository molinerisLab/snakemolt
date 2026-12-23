---
chapter: 9
---

# 9. Restoring a project after cloning

Imagine a colleague checking out the project you built. Git carries the rules, configurations, example inputs and documentation. Each analysis also needs a working directory with links into the checkout. Those directories live under the Git-ignored `results/` tree.

## See the checkout as your colleague would

From `demo`, make a local clone beside it. This exercise also works offline.

```bash { .copy title="Run in terminal" }
cd ..
git clone -q demo demo-clone
cd demo-clone
snakemolt tree
```

```output title="Expected output"
base  [no working directory]
├── long_words  [frozen, no working directory]
└── top10  [frozen, no working directory]
```

The names and ancestry come from tracked files. The status beside each name comes from this checkout. Trying to run the existing `base` gives a specific instruction.

<!-- tutorial: fails -->
```bash { .copy title="Run in terminal" }
snakemolt run base -c1
```

```output title="Expected output"
snakemolt: results/base does not exist (a clone has no results/): create it with 'snakemolt restore base'.
```

## Restore one analysis or all of them

Pass an existing analysis name to `restore`. You can supply several names in one call.

```bash { .copy title="Run in terminal" }
snakemolt restore base
```

```output title="Expected output"
Created results/base/: no outputs yet, the first run builds them.
```

Inspect the two links before running a job.

```bash { .copy title="Run in terminal" }
ls results/base
```

```output title="Expected output"
config.yaml
workflow
```

Use `restore` without arguments to prepare every tracked analysis. Repeating it on a healthy checkout is safe. It also adds missing entry-point links to existing working directories.

```bash { .copy title="Run in terminal" }
snakemolt restore
snakemolt restore
```

```output title="Expected output"
Created results/long_words/, results/top10/: no outputs yet, the first run builds them.
Every analysis already has its working directory.
```

## Rebuild a result

Run the frozen analysis. Its settings came across in its committed snapshot. The workflow will read the three example inputs and execute all six steps because this working directory starts empty.

```bash { .copy title="Run in terminal" }
snakemolt run long_words -c1
```

```output title="Expected output"
...
6 of 6 steps (100%) done
...
```

```bash { .copy title="Run in terminal" }
cat results/long_words/results/stats/top_words.tsv
```

```output title="Expected output"
word	count
skin	4
rules	3
snake	3
```

The clone has produced its own table and run record. Historical output files and their original `.runs/` records live with the original working directory or its backup. When applying this to your own project, make its external input data available at the configured paths before running.

## Try a change in a workspace

A derived analysis can differ in its settings, rules and private scripts. A direct edit to shared code, such as the script of a module, reaches every analysis at once. Try such an edit in a **workspace** first: a second copy of the project in `worktrees/<name>/`, with its own files, its own Git branch and its own results.

Start in `demo-clone`. Create a workspace named `trial` and bring along the results of `long_words`, so that only the steps you change run again.

```bash { .copy title="Run in terminal" }
snakemolt workspace add trial long_words --copy
cd worktrees/trial
```

```output title="Expected output"
  git worktree add --lock --reason 'Can hold the only copy of results. Remove it with: snakemolt workspace remove' -b workspace/trial worktrees/trial
Workspace 'trial' is ready in worktrees/trial and is on the new branch workspace/trial.
Created results/long_words/ by copy (10 files, ... kB, 5 metadata records).
Source: .../demo-clone/results/long_words
Linked .snakemolt/envs to .../demo-clone/.snakemolt/envs.
Next: cd worktrees/trial
```

Snakemolt shows each Git command that changes something. Without `--copy`, the results are copied on write, which takes no extra space but needs a filesystem that supports it, such as APFS, Btrfs or XFS. The main project must have no unsaved changes when you add a workspace.

A workspace is an ordinary project, so every command works in it. Edit the shared script to write the words in capitals.

```python { .copy title="workflow/modules/stats/workflow/scripts/top_words.py" }
rows = []
with open(snakemake.input.merged) as f:
    for line in f:
        word, count = line.rstrip("\n").split("\t")
        rows.append((word, int(count)))
rows.sort(key=lambda r: (-r[1], r[0]))
with open(snakemake.output.top, "w") as out:
    out.write("word\tcount\n")
    for word, count in rows[: snakemake.params.n]:
        out.write(f"{word.upper()}\t{count}\n")
```

`snakemolt save` lists every changed file and commits them all. Then run the analysis as usual.

```bash { .copy title="Run in terminal" }
snakemolt save -m "Write the words in capitals"
snakemolt run long_words -c1
cat results/long_words/results/stats/top_words.tsv
```

```output title="Expected output"
  changed  workflow/modules/stats/workflow/scripts/top_words.py
  git add -A
  git commit -q -m 'Write the words in capitals'
Saved on branch workspace/trial as ...
...
2 of 2 steps (100%) done
...
word	count
SKIN	4
RULES	3
SNAKE	3
```

Only the step with the edited script and the final target ran. The main project still has the old script and the old table.

`save` stops before it commits anything that does not belong in Git, such as a file above 10 MB, and tells you what to do.

## Keep or discard the change

Return to the main project and see what the workspace holds.

```bash { .copy title="Run in terminal" }
cd ../..
snakemolt workspace list
```

```output title="Expected output"
Workspaces:
  trial  worktrees/trial  1 commit to keep; results to keep: long_words (last run succeeded)
```

`keep` brings the commits into the main project and moves the new results there. The main project already has results of `long_words`, so `--replace` is needed. The old ones are not deleted: they are set aside in the workspace.

```bash { .copy title="Run in terminal" }
snakemolt workspace keep trial --replace
cat results/long_words/results/stats/top_words.tsv
```

```output title="Expected output"
  git merge --ff-only --no-overwrite-ignore workspace/trial
Kept workspace 'trial': 1 commit added to the main project.
Moved results/long_words here. The old one is now worktrees/trial/results/long_words.replaced.
To see what would run now: snakemolt run long_words -n
worktrees/trial is still there, with files that the main project lacks:
  results/long_words.replaced (old results of the main project)
Copy what you need by hand. To delete the rest for good: snakemolt workspace remove trial --discard-results
word	count
SKIN	4
RULES	3
SNAKE	3
```

The other analyses now share the new script too, and their next run updates their tables. Finally, delete the workspace. `--discard-results` confirms that the old results in it can go.

```bash { .copy title="Run in terminal" }
snakemolt workspace remove trial --discard-results
```

```output title="Expected output"
  git worktree unlock worktrees/trial
  git worktree remove worktrees/trial
  git branch -d workspace/trial
Removed workspace 'trial'.
```

To discard a change instead, skip `keep` and run the same `remove`. Without `--discard-results`, `remove` stops and lists what exists only in the workspace. It keeps the branch if the main project lacks some of its commits, and `snakemolt workspace add trial` then brings the workspace back.

If the main project got new commits in the meantime, `keep` stops and gives the `git merge` command that brings them into the workspace. Run the affected analyses again there, then keep it.

### Inputs that Git does not track

Large inputs are usually listed in `.gitignore`, so a workspace has no copy of them. Snakemolt links what Git ignores under `data/` to the main project. Name other folders in `snakemolt.toml`:

```toml
[workspace]
link = ["data", "references"]
```

The files are shared: editing one in place changes it for the main project too. To try another version, delete the link in the workspace and put your file there.

## Use another checkout yourself

If you know Git, you can also reuse results between a clone or worktree of your own and this project. Snakemolt copies them only when you name the source with `--from`.

```bash { .copy title="Run in terminal" }
git worktree add -q -b try-summary ../demo-trial
cd ../demo-trial
snakemolt derive long_words trial --from ../demo-clone --copy --dry-run
snakemolt derive long_words trial --from ../demo-clone --copy
```

The parent's definition comes from the current checkout. Only eligible results, metadata, logs and run history come from `--from`. You can also seed the **same analysis**, without deriving a child.

```bash { .copy title="Run in terminal" }
snakemolt restore long_words --from ../demo-clone --copy
snakemolt trace results/long_words/results/stats/top_words.tsv
```

Use `--reuse-results` for space-efficient, independent copies on write when the filesystem supports them. Use `--copy` for full copies. **With `--hardlink`, an in-place edit can also change the original.** The metadata and run records are always separate.

Across checkouts, Snakemolt checks that external inputs are the ones the results were made from. It compares them with the checksums that Snakemake recorded. Snakemake records none for files above 1 MB. Those must be the same file or have the same content as in the source, and must not have changed there since the results were made. If an input fails the check, the affected outputs and downstream results stay behind. Use `--dry-run` to see what qualifies. The next run still applies Snakemake's [rerun rules and limitations](05-reuse.md). Keep the source idle during transfer.

In a linked worktree, `new`, `derive` and `restore` link a missing `.snakemolt/envs` to the main checkout's cache. Existing caches are preserved. Outside workspaces, inputs such as `data/` remain your responsibility. A separate clone gets its own cache.

Commit the definition, merge the branch from the original checkout, and bring the results back **before removing the worktree**, since Git ignores them.

```bash { .copy title="Run in terminal" }
git add config/trial.yaml config/lineage/trial.yaml
git commit -qm "Derive trial"
cd ../demo-clone
git merge -q --ff-only try-summary
snakemolt restore trial --from ../demo-trial --copy
git worktree remove ../demo-trial
git branch -qd try-summary
```

Stay in `demo-clone` for the [workflow-author exercise](10-workflow-helpers.md).
