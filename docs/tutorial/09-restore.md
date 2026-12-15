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

Stay in `demo-clone` for the [workflow-author exercise](10-workflow-helpers.md).
