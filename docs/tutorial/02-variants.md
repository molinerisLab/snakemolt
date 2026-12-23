---
chapter: 2
---

# 2. Variants that follow their parent

Say you want the same analysis, counting only words of four letters or more. Instead of copying `base`, *derive* a child from it.

## Derive a child

Create `long_words` as a child of `base`:

```bash { .copy title="Run in terminal" }
snakemolt derive base long_words
```

```output title="Expected output"
Derived 'long_words' from 'base', with no outputs.

Suggested commit (or 'snakemolt save -m MESSAGE' to commit every change):
  git add config/long_words.yaml config/lineage/long_words.yaml && git commit -m 'Derive long_words from base'
```

Look at its configuration file:

```bash { .copy title="Run in terminal" }
cat config/long_words.yaml
```

```output title="Expected output"
parent: base
# Settings of long_words that differ from base:
```

The child starts with no settings of its own and no results. Open `config/long_words.yaml` in an editor and add the one setting that differs, so that it reads:

```yaml { .copy title="config/long_words.yaml" }
parent: base
# Settings of long_words that differ from base:
count:
  min_length: 4
```

Commit it:

```bash { .copy title="Run in terminal" }
git add config
git commit -qm "Derive long_words from base"
```

`derive` also wrote `config/lineage/long_words.yaml`. Snakemolt maintains that file: it records the parent's configuration and per-ancestor baseline evidence (effective settings, rule chains, shared rule identities, and private script digests) at the moment the child was derived, so later promotions can detect divergent edits.

## See where each value comes from

Show the configuration a run of `long_words` will see:

```bash { .copy title="Run in terminal" }
snakemolt show-config long_words
```

```output title="Expected output"
# long_words: live, parent base; chain: base > long_words
data_dir: ../../data  # defaults
samples: [s1, s2, s3]  # defaults
count:
  min_length: 4  # this analysis
stats:
  top_n: 5  # defaults
```

Read the header from left to right. Snakemolt starts with `config/defaults.yaml`, applies `config/base.yaml`, then applies `config/long_words.yaml`. The comment beside each value names the layer that supplied it. Nested mappings merge key by key. A scalar or a list replaces the earlier value in full, so a child setting `samples: [s1]` selects just that sample.

Use `--plain` when you want the resolved YAML without per-value annotations. The first comment still identifies the analysis.

```bash { .copy title="Run in terminal" }
snakemolt show-config long_words --plain
```

```output title="Expected output"
# long_words: live, parent base; chain: base > long_words
data_dir: ../../data
samples: [s1, s2, s3]
count:
  min_length: 4
stats:
  top_n: 5
```

Show how the analyses relate:

```bash { .copy title="Run in terminal" }
snakemolt tree
```

```output title="Expected output"
base  [last run succeeded]
└── long_words  [never run]
```

Run the child:

```bash { .copy title="Run in terminal" }
snakemolt run long_words -c1
```

```output title="Expected output"
...
6 of 6 steps (100%) done
...
```

Look at its result. Short words like *the* and *a* are gone:

```bash { .copy title="Run in terminal" }
cat results/long_words/results/stats/top_words.tsv
```

```output title="Expected output"
word	count
skin	4
rules	3
snake	3
files	2
grows	2
```

## A change to the parent reaches the child

`long_words` is *live*: it follows `base` for every setting it doesn't set itself. Change `base` to keep only the three most frequent words, so that `config/base.yaml` reads:

```yaml { .copy title="config/base.yaml" }
# Analysis base: only the settings that differ from config/defaults.yaml.
stats:
  top_n: 3
```

Commit it:

```bash { .copy title="Run in terminal" }
git commit -qam "base: keep the top 3 words"
```

Show the child's configuration again:

```bash { .copy title="Run in terminal" }
snakemolt show-config long_words
```

```output title="Expected output"
# long_words: live, parent base; chain: base > long_words
data_dir: ../../data  # defaults
samples: [s1, s2, s3]  # defaults
count:
  min_length: 4  # this analysis
stats:
  top_n: 3  # inherited from base
```

`top_n` is now 3, inherited from `base`. Run both analyses. Snakemake sees that a parameter changed and reruns only the last step:

```bash { .copy title="Run in terminal" }
snakemolt run base -c1
```

```output title="Expected output"
...
2 of 2 steps (100%) done
...
```

```bash { .copy title="Run in terminal" }
snakemolt run long_words -c1
```

```output title="Expected output"
...
2 of 2 steps (100%) done
...
```

Look at the child's result again:

```bash { .copy title="Run in terminal" }
cat results/long_words/results/stats/top_words.tsv
```

```output title="Expected output"
word	count
skin	4
rules	3
snake	3
```

The change to `top_n` reached the child through its `parent` entry. If you derive another child from `long_words`, it inherits both `min_length: 4` and `top_n: 3`. To send a child's change back up the tree, use [promotion](06-promote.md).

!!! tip "Where to make the next edit"
    Put an experiment in the analysis YAML, its private rule file or its private script. Edit shared files under `workflow/` for a project-wide code change. Live analyses also inherit new defaults for settings they have left open. A frozen analysis takes its configuration from a snapshot.

Next: [changing a rule for one analysis](03-overrides.md).
