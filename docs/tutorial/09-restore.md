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

## Try a change in a Git worktree

Start in `demo-clone`. Git can give an experiment its own checkout and branch. Snakemolt can then seed a working directory from the results you just built. Make the inputs available first. In this example Git already tracks them.

```bash { .copy title="Run in terminal" }
git worktree add -q -b try-summary ../demo-trial
cd ../demo-trial
snakemolt derive long_words trial --from ../demo-clone --copy --dry-run
snakemolt derive long_words trial --from ../demo-clone --copy
```

The parent definition comes from the current checkout. Only eligible results, metadata, logs and run history come from `--from`. For a refactor of the shared workflow, you can also seed the **same analysis** without deriving another child.

```bash { .copy title="Run in terminal" }
snakemolt restore long_words --from ../demo-clone --copy
snakemolt trace results/long_words/results/stats/top_words.tsv
```

Use `--reuse-results` for space-efficient, independent reflinks when the filesystem supports them. Use `--copy` for independent full copies. **With `--hardlink`, an in-place edit can also change the baseline.** The metadata and run records are always separate.

Across checkouts, Snakemolt compares external input files with the producing job's recorded SHA-256 checksums. If a file changed, is missing or has no usable checksum, the affected outputs and downstream results stay behind. Snakemake 9.27 defaults to a 1 MB checksum limit. For larger inputs, set `--max-checksum-file-size` high enough **on the run that produces the source results** if the extra reading time is worthwhile. Raising it later won't add checksums to existing records. Use `--dry-run` to see what qualifies. The next run still applies Snakemake's [rerun rules and limitations](05-reuse.md). Keep the source idle during transfer.

In a linked worktree, `new`, `derive` and `restore` link a missing `.snakemolt/envs` to the main checkout's cache. Existing caches are preserved. Inputs such as `data/` remain your responsibility. A separate clone can supply results with `--from` but gets its own cache.

## Keep a successful experiment

Change just the summary size, commit the definition and run the variant.

```bash { .copy title="Run in terminal" }
echo 'stats: {top_n: 1}' >> config/trial.yaml
git add config/trial.yaml config/lineage/trial.yaml
git commit -qm "Keep a one-word summary"
snakemolt run trial -c1
```

Merge the branch from the original checkout. Git carries the definition. Bring the results back explicitly **before removing the worktree**, since Git ignores the working directories and their run records.

```bash { .copy title="Run in terminal" }
cd ../demo-clone
git merge --ff-only try-summary
snakemolt restore trial --from ../demo-trial --copy
snakemolt run trial -c1
cat results/trial/results/stats/top_words.tsv
```

```output title="Expected output"
...
word	count
skin	4
```

After checking the result, remove the temporary checkout and merged branch.

```bash { .copy title="Run in terminal" }
git worktree remove ../demo-trial
git branch -d try-summary
```

To discard an experiment instead, skip the merge and transfer. Check for work you want to keep before removing the checkout. Deleting an unmerged branch with `git branch -D` discards its branch reference.

Stay in `demo-clone` for the [workflow-author exercise](10-workflow-helpers.md).

## Derive an isolated variant

Continue in `demo-clone`. Use this example when you want to edit shared workflow files without changing the baseline. Start in a clean, committed project at the Git repository root with an analysis named `base`.

```bash { .copy title="Run in terminal" }
snakemolt derive base isolated --worktree --copy --dry-run
snakemolt derive base isolated --worktree --copy
snakemolt run isolated -c1
```

For a project named `demo-clone`, edit `../demo-clone-variants/isolated/config/isolated.yaml` and the workflow in that same checkout. Commit the new config and lineage files there using the printed suggestion. The branch starts at the parent's committed revision. Changes you make on the original branch stay there. Within the new checkout, the child still inherits from its local copy of `base`.

Omit `--copy` to start empty or use `--reuse-results` on a filesystem that supports reflinks. Keep the parent idle during transfer. The preview checks which results qualify. This mode excludes hardlinks so editing a copied file cannot change the parent.

The primary project keeps `results/isolated/`, including run history, even if you remove the clean isolated checkout with Git. The checkout's own `results/isolated` links there. Paths like `../../data` resolve to the primary project's inputs. Changes to shared inputs can affect both analyses. Keep the checkout in place to rerun the child. Removing it breaks the workflow links and automatic reattachment is not available yet.

From the primary project, use `snakemolt run isolated -c1` or, after committing the child, `snakemolt derive isolated next_variant --worktree`. For other commands, work inside the new checkout or use `snakemolt -C ../demo-clone-variants/isolated show-config isolated`. The primary project’s tree lists its own definitions. Push each branch you want collaborators to receive and back up the results separately.
