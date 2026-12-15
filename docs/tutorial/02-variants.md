---
chapter: 2
---

# 2. Variants that follow their parent

Say you want the same analysis, counting only words of four letters or more. Instead of copying `base`, *derive* a child from it.

## Derive a child

Create `long_words` as a child of `base`:

```bash
snakemolt derive base long_words
```

```output
Derived 'long_words' from 'base', with no outputs.

Suggested commit (snakemolt never commits):
  git add config/long_words.yaml config/lineage/long_words.yaml && git commit -m 'Derive long_words from base'
```

Look at its configuration file:

```bash
cat config/long_words.yaml
```

```output
parent: base
# Settings of long_words that differ from base:
```

The child starts with no settings of its own and no results. Open `config/long_words.yaml` in an editor and add the one setting that differs, so that it reads:

```yaml title="config/long_words.yaml"
parent: base
# Settings of long_words that differ from base:
count:
  min_length: 4
```

Commit it:

```bash
git add config
git commit -qm "Derive long_words from base"
```

`derive` also wrote `config/lineage/long_words.yaml`. Snakemolt maintains that file: it records the parent's configuration and per-ancestor baseline evidence (effective settings, rule chains, shared rule identities, and private script digests) at the moment the child was derived, so later promotions can detect divergent edits.

## See where each value comes from

Show the configuration a run of `long_words` will see:

```bash
snakemolt show-config long_words
```

```output
# long_words: live, parent base; chain: base > long_words
data_dir: ../../data  # defaults
samples: [s1, s2, s3]  # defaults
count:
  min_length: 4  # this analysis
stats:
  top_n: 5  # defaults
```

The comment after each value says where it comes from: the project defaults, this analysis, or a parent.

Show how the analyses relate:

```bash
snakemolt tree
```

```output
base  [last run succeeded]
└── long_words  [never run]
```

Run the child:

```bash
snakemolt run long_words -c1
```

```output
...
6 of 6 steps (100%) done
...
```

Look at its result. Short words like *the* and *a* are gone:

```bash
cat results/long_words/results/stats/top_words.tsv
```

```output
word	count
skin	4
rules	3
snake	3
files	2
grows	2
```

## A change to the parent reaches the child

`long_words` is *live*: it follows `base` for every setting it doesn't set itself. Change `base` to keep only the three most frequent words, so that `config/base.yaml` reads:

```yaml title="config/base.yaml"
# Analysis base: only the settings that differ from config/defaults.yaml.
stats:
  top_n: 3
```

Commit it:

```bash
git commit -qam "base: keep the top 3 words"
```

Show the child's configuration again:

```bash
snakemolt show-config long_words
```

```output
# long_words: live, parent base; chain: base > long_words
data_dir: ../../data  # defaults
samples: [s1, s2, s3]  # defaults
count:
  min_length: 4  # this analysis
stats:
  top_n: 3  # inherited from base
```

`top_n` is now 3, inherited from `base`. Run both analyses. Snakemake sees that a parameter changed and reruns only the last step:

```bash
snakemolt run base -c1
```

```output
...
2 of 2 steps (100%) done
...
```

```bash
snakemolt run long_words -c1
```

```output
...
2 of 2 steps (100%) done
...
```

Look at the child's result again:

```bash
cat results/long_words/results/stats/top_words.tsv
```

```output
word	count
skin	4
rules	3
snake	3
```

This is what live inheritance is for: a fix or a new setting in a parent reaches every live child, without editing each one. You can derive arbitrarily deep trees (`A` → `B` → `C` → …) with ordinary local modules and no Git submodules. Changes flow downward along live `parent:` edges only; moving a correction upward always requires an explicit `snakemolt promote`.

!!! note "Shared files vs. private variants"
    `workflow/Snakefile`, shared modules under `workflow/modules/`, shared scripts, shared rules, and `config/defaults.yaml` are project-wide. Direct edits there affect every analysis that uses them (including frozen analyses). Keep experiments private inside `config/<analysis>.yaml`, `workflow/rules/<analysis>.smk`, and `workflow/analysis_scripts/<analysis>/`.

Next: [changing a rule for one analysis](03-overrides.md).
