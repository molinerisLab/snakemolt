# 2. Variants that follow their parent

Say you want the same analysis, counting only words of four letters or more. Instead of copying `base`, derive a child from it:

```console
$ snakemolt derive base long_words
Derived 'long_words' from 'base', with no outputs.

Suggested commit (snakemolt never commits):
  git add config/long_words.yaml config/lineage/long_words.yaml && git commit -m 'Derive long_words from base'
$ cat config/long_words.yaml
parent: base
# Settings of long_words that differ from base:
```

The child starts with no settings of its own and no results. Add the one setting that differs, so that `config/long_words.yaml` reads:

```yaml title="config/long_words.yaml"
parent: base
# Settings of long_words that differ from base:
count:
  min_length: 4
```

```console
$ git add config
$ git commit -qm "Derive long_words from base"
```

`derive` also wrote `config/lineage/long_words.yaml`. Snakemolt maintains that file: it records the parent's configuration at the moment of derivation, and later every freeze.

## Where each value comes from

`show-config` prints the configuration a run of the analysis will see, and where each value comes from:

```console
$ snakemolt show-config long_words
# long_words: live, parent base; chain: base > long_words
data_dir: ../../data  # defaults
samples: [s1, s2, s3]  # defaults
count:
  min_length: 4  # this analysis
stats:
  top_n: 5  # defaults
```

`tree` shows how the analyses relate:

```console
$ snakemolt tree
base  [last run succeeded]
└── long_words  [never run]
$ snakemolt run long_words -c1
...
6 of 6 steps (100%) done
...
$ cat results/long_words/results/stats/top_words.tsv
word	count
skin	4
rules	3
snake	3
files	2
grows	2
```

## A change to the parent reaches the child

`long_words` is *live*: it follows `base` for every setting it doesn't set itself. Change `base` to keep only the three most frequent words:

```yaml title="config/base.yaml"
# Analysis base: only the settings that differ from config/defaults.yaml.
stats:
  top_n: 3
```

```console
$ git commit -qam "base: keep the top 3 words"
$ snakemolt show-config long_words
# long_words: live, parent base; chain: base > long_words
data_dir: ../../data  # defaults
samples: [s1, s2, s3]  # defaults
count:
  min_length: 4  # this analysis
stats:
  top_n: 3  # inherited from base
```

Run both analyses. Snakemake sees that a parameter changed and reruns only the last step:

```console
$ snakemolt run base -c1
...
2 of 2 steps (100%) done
...
$ snakemolt run long_words -c1
...
2 of 2 steps (100%) done
...
$ cat results/long_words/results/stats/top_words.tsv
word	count
skin	4
rules	3
snake	3
```

This is what live inheritance is for: a fix or a new setting in a parent reaches every live child, without editing each one.

Next: [changing a rule for one analysis](03-overrides.md).
