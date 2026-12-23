---
chapter: 4
---

# 4. Freezing and checking

## Freeze an analysis

Live children are convenient while you explore. But once an analysis's results go into a figure, you want its settings to stop moving. `freeze` detaches an analysis from its parent: it keeps its current full configuration and stops following the parent.

Freeze `long_words`:

```bash { .copy title="Run in terminal" }
snakemolt freeze long_words
```

```output title="Expected output"
Froze 'long_words' from base: config/long_words.yaml now holds its full configuration.

Suggested commit (or 'snakemolt save -m MESSAGE' to commit every change):
  git add config/long_words.yaml config/lineage/long_words.yaml && git commit -m 'Freeze long_words'
```

Look at its configuration file now:

```bash { .copy title="Run in terminal" }
cat config/long_words.yaml
```

```output title="Expected output"
# Frozen snapshot of analysis long_words, taken ... from base.
# It holds the full configuration: defaults and parent changes no longer apply.
# Edit it only to correct a value or to add a key that newer workflow code requires
# ('snakemolt check' names them).
frozen_from: base
data_dir: ../../data
samples:
- s1
- s2
- s3
count:
  min_length: 4
stats:
  top_n: 3
```

Commit it:

```bash { .copy title="Run in terminal" }
git add config
git commit -qm "Freeze long_words"
```

Now change `base` again, so that `config/base.yaml` reads:

```yaml { .copy title="config/base.yaml" }
# Analysis base: only the settings that differ from config/defaults.yaml.
stats:
  top_n: 2
```

Commit it:

```bash { .copy title="Run in terminal" }
git commit -qam "base: keep the top 2 words"
```

The frozen `long_words` keeps `top_n: 3`:

```bash { .copy title="Run in terminal" }
snakemolt show-config long_words
```

```output title="Expected output"
# long_words: frozen (from base); chain: long_words
data_dir: ../../data  # frozen snapshot
samples: [s1, s2, s3]  # frozen snapshot
count:
  min_length: 4  # frozen snapshot
stats:
  top_n: 3  # frozen snapshot
```

The live `no_stopwords` follows `base` to 2:

```bash { .copy title="Run in terminal" }
snakemolt show-config no_stopwords
```

```output title="Expected output"
...
stats:
  top_n: 2  # inherited from base
```

`tree` marks the frozen analysis:

```bash { .copy title="Run in terminal" }
snakemolt tree
```

```output title="Expected output"
base  [last run succeeded]
├── long_words  [frozen, last run succeeded]
└── no_stopwords  [last run succeeded]
```

!!! note "What the snapshot contains"
    `frozen_from: base` records ancestry for `tree`. Resolution now starts at the snapshot in `config/long_words.yaml`. Freeze also materializes inherited rule overrides and private managed scripts. Shared workflow code, environments and input data can still change. The run record identifies the workflow commit used for a particular result.

## Check the whole project

Use `check` after editing configuration or private rules. It follows each parent chain, combines the project and module schemas, and validates the resolved settings. It also checks the lineage files and the manifests that connect private scripts to rules. This gives you a project-wide check before scheduling jobs.

```bash { .copy title="Run in terminal" }
snakemolt check
```

```output title="Expected output"
All analyses resolve, validate and agree with their lineage.
```

It catches mistakes before a run starts. To see that, give `no_stopwords` a value the schema doesn't accept, so that `config/no_stopwords.yaml` reads:

```yaml { .copy title="config/no_stopwords.yaml" }
parent: base
# Settings of no_stopwords that differ from base:
stats:
  top_n: many
```

Check again:

<!-- tutorial: fails -->
```bash { .copy title="Run in terminal" }
snakemolt check
```

```output title="Expected output"
error: analysis no_stopwords: invalid /stats/top_n: 'many' is not of type 'integer'

1 error(s), 0 warning(s).
```

A run of `no_stopwords` would stop with the same message before running any rule. Undo the change:

```bash { .copy title="Run in terminal" }
git checkout config/no_stopwords.yaml
```

Check once more:

```bash { .copy title="Run in terminal" }
snakemolt check
```

```output title="Expected output"
All analyses resolve, validate and agree with their lineage.
```

## Delete an analysis

An analysis that live analyses inherit from can't be deleted. Try it with `base`:

<!-- tutorial: fails -->
```bash { .copy title="Run in terminal" }
snakemolt delete base
```

```output title="Expected output"
snakemolt: base has live children (no_stopwords), which inherit from it. Freeze them first ('snakemolt freeze <child>') or delete them.
```

By default `delete` removes the analysis definition, lineage and owned rules and managed scripts. Its working directory stays on disk. Add `--workdir` to remove that directory too, including tables and run records, which Git normally ignores. Here the disposable `no_stopwords` example has no children and we are finished with its files.

```bash { .copy title="Run in terminal" }
snakemolt delete no_stopwords --workdir
```

```output title="Expected output"
Deleted analysis 'no_stopwords': its tracked files and results/no_stopwords. Git history keeps the files.
...
```

Commit the deletion:

```bash { .copy title="Run in terminal" }
git add -A
git commit -qm "Delete analysis no_stopwords"
```

Show what's left:

```bash { .copy title="Run in terminal" }
snakemolt tree
```

```output title="Expected output"
base  [last run succeeded]
└── long_words  [frozen, last run succeeded]
```

The frozen `long_words` still appears beneath `base` because the tree remembers where it came from. Its last-run status tells you the outcome of that recorded run. To find out whether current settings would schedule any jobs, use a Snakemake dry run.

Next: [reusing a parent's results](05-reuse.md).
