---
chapter: 4
---

# 4. Freezing and checking

## Freeze an analysis

Live children are convenient while you explore. But once an analysis's results go into a figure, you want its settings to stop moving. `freeze` detaches an analysis from its parent: it keeps its current full configuration and stops following the parent.

Freeze `long_words`:

```bash
snakemolt freeze long_words
```

```output
Froze 'long_words' from base: config/long_words.yaml now holds its full configuration.

Suggested commit (snakemolt never commits):
  git add config/long_words.yaml config/lineage/long_words.yaml && git commit -m 'Freeze long_words'
```

Look at its configuration file now:

```bash
cat config/long_words.yaml
```

```output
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

```bash
git add config
git commit -qm "Freeze long_words"
```

Now change `base` again, so that `config/base.yaml` reads:

```yaml title="config/base.yaml"
# Analysis base: only the settings that differ from config/defaults.yaml.
stats:
  top_n: 2
```

Commit it:

```bash
git commit -qam "base: keep the top 2 words"
```

The frozen `long_words` keeps `top_n: 3`:

```bash
snakemolt show-config long_words
```

```output
# long_words: frozen (from base); chain: long_words
data_dir: ../../data  # frozen snapshot
samples: [s1, s2, s3]  # frozen snapshot
count:
  min_length: 4  # frozen snapshot
stats:
  top_n: 3  # frozen snapshot
```

The live `no_stopwords` follows `base` to 2:

```bash
snakemolt show-config no_stopwords
```

```output
...
stats:
  top_n: 2  # inherited from base
```

`tree` marks the frozen analysis:

```bash
snakemolt tree
```

```output
base  [last run succeeded]
├── long_words  [frozen, last run succeeded]
└── no_stopwords  [last run succeeded]
```

!!! note "What freezing does not freeze"
    Freezing fixes an analysis's *configuration*, copies the rule overrides it inherited, and materializes independent copies of any inherited private managed scripts (so later edits to or deletion of a former owner cannot change the frozen analysis or its live children). The shared workflow code (`workflow/Snakefile`, shared modules, shared scripts, and shared rules), software environment, and external data stay shared, so a later direct edit to a shared rule or shared script still reaches a frozen analysis. To get back the exact code a result was made with, use the Git commit in its run record.

## Check the whole project

`snakemolt check` resolves every analysis's configuration, validates it against the workflow's schema, checks private script manifests (containment, symlink safety, compatibility with `@supersedes`, and unmanaged/orphan files under `workflow/analysis_scripts/`), and compares each analysis with its lineage file:

```bash
snakemolt check
```

```output
All analyses resolve, validate and agree with their lineage.
```

It catches mistakes before a run starts. To see that, give `no_stopwords` a value the schema doesn't accept, so that `config/no_stopwords.yaml` reads:

```yaml title="config/no_stopwords.yaml"
parent: base
# Settings of no_stopwords that differ from base:
stats:
  top_n: many
```

Check again:

<!-- tutorial: fails -->
```bash
snakemolt check
```

```output
error: analysis no_stopwords: invalid /stats/top_n: 'many' is not of type 'integer'

1 error(s), 0 warning(s).
```

A run of `no_stopwords` would stop with the same message before running any rule. Undo the change:

```bash
git checkout config/no_stopwords.yaml
```

Check once more:

```bash
snakemolt check
```

```output
All analyses resolve, validate and agree with their lineage.
```

## Delete an analysis

An analysis that live analyses inherit from can't be deleted. Try it with `base`:

<!-- tutorial: fails -->
```bash
snakemolt delete base
```

```output
snakemolt: base has live children (no_stopwords), which inherit from it. Freeze them first ('snakemolt freeze <child>') or delete them.
```

`no_stopwords` has no children, so it can go. `--workdir` also removes its results:

```bash
snakemolt delete no_stopwords --workdir
```

```output
Deleted analysis 'no_stopwords': its tracked files and results/no_stopwords. Git history keeps the files.

Suggested commit (snakemolt never commits):
  git add config/no_stopwords.yaml workflow/rules/no_stopwords.smk config/lineage/no_stopwords.yaml && git commit -m 'Delete analysis no_stopwords'
```

Commit the deletion:

```bash
git add -A
git commit -qm "Delete analysis no_stopwords"
```

Show what's left:

```bash
snakemolt tree
```

```output
base  [last run succeeded]
└── long_words  [frozen, last run succeeded]
```

That's the core of Snakemolt: analyses that share one workflow, inherit their settings, override rules and scripts locally, freeze (materializing inherited overrides and managed scripts), and leave a record of every run. When deleting an analysis, Snakemolt also removes its tracked managed scripts and refuses if `workflow/analysis_scripts/<analysis>/` holds unmanaged files. The next chapters build on it: a child that starts from its parent's results, a variant promoted into its parent, comparing and tracing results, and documentation generated from the workflow.

Next: [reusing a parent's results](05-reuse.md).
