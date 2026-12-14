# 1. A project and its first analysis

## Create the project

`snakemolt init` writes a project skeleton; `--example` adds a small workflow to try things on.

```console
$ snakemolt init demo --example
Created Snakemolt project 'demo' in .../demo with the example workflow.
Created a Git repository.

Next:
  cd demo
  git add -A && git commit -m 'Snakemolt project skeleton'
  snakemolt new <analysis>
$ cd demo
$ git add -A
$ git commit -qm "Snakemolt project skeleton"
```

!!! note "Snakemolt and Git"
    A Snakemolt project is a Git repository. Snakemolt never commits for you. But the commands that derive, freeze or delete analyses refuse to work on files with uncommitted changes, and every run records the commit it ran from. So the tutorial commits after each step (`-q` only keeps Git quiet).

## What's in it

```text
demo/
├── config/
│   ├── defaults.yaml        every setting, with its default value
│   └── lineage/             written by Snakemolt: where each analysis came from
├── data/                    the example's input: three short text files
├── workflow/
│   ├── Snakefile            loads Snakemolt, the rules and the modules
│   ├── rules/count.smk      counts the words of each sample, then merges the counts
│   ├── modules/stats/       a module that keeps the most frequent words
│   ├── schemas/             the JSON schema every analysis's configuration must pass
│   └── profiles/default/    Snakemake options shared by every analysis
└── snakemolt.toml           the Snakemolt version this project expects
```

The workflow is ordinary Snakemake. The Snakemolt-specific part is two lines in `workflow/Snakefile`: `snakemolt.setup()` at the top, and `SM.finalize()` at the end. In between you write rules, includes and modules as usual:

```console
$ cat workflow/Snakefile
#: @module: Project entry point: loads Snakemolt, imports the modules, defines the targets.
import snakemolt

SM = snakemolt.setup(workflow, config)


rule all:
    input:
        SM.targets(["results/stats/top_words.tsv"]),


# Modules: one per stage. In a real project each is a git submodule.
module stats:
    snakefile: SM.path("modules/stats/workflow/Snakefile")
    config: config

use rule * from stats as stats_*

# Project rules that no module provides.
include: SM.path("rules/count.smk")

# Rule overrides of this analysis and its ancestors (workflow/rules/<analysis>.smk).
for _f in SM.override_files():
    include: _f

SM.finalize()
```

The `#:` comments document the workflow. A coming `snakemolt docs` command will turn them into reference pages.

Every setting the workflow reads has a default in `config/defaults.yaml`:

```console
$ cat config/defaults.yaml
# Every default of the project, including each module's section.
# Analyses override these in config/<analysis>.yaml.

# Input text files, one per sample: <data_dir>/<sample>.txt (relative to results/<analysis>/).
data_dir: ../../data
samples: [s1, s2, s3]

count:
  min_length: 1        # words shorter than this are not counted

stats:                 # module workflow/modules/stats
  top_n: 5             # how many words the summary keeps
```

## Add an analysis

An analysis is one configuration of the workflow, with its own results.

```console
$ snakemolt new base
Created analysis 'base': config/base.yaml and results/base/.

Suggested commit (snakemolt never commits):
  git add config/base.yaml && git commit -m 'New analysis base'
$ cat config/base.yaml
# Analysis base: only the settings that differ from config/defaults.yaml.
$ git add config/base.yaml
$ git commit -qm "New analysis base"
```

`config/base.yaml` has no settings yet, so `base` uses every default. An analysis's file only ever lists what differs.

## Run it

```console
$ snakemolt run base -c1
...
6 of 6 steps (100%) done
...
```

`snakemolt run base` runs Snakemake in the analysis's *working directory*, `results/base/`. Every argument after the analysis name goes to Snakemake. You can also run Snakemake yourself: `cd results/base && snakemake -c1` does the same thing, because the working directory holds everything Snakemake needs:

```console
$ ls results/base
config.yaml
results
workflow
$ readlink results/base/config.yaml results/base/workflow
../../config/base.yaml
../../workflow
```

`config.yaml` and `workflow` are links back into the project. So every analysis runs the same workflow code, and each reads its own configuration.

The workflow's output paths, such as `results/stats/top_words.tsv`, are relative to the working directory. So each analysis's results stay apart, and no rule needs the analysis name in its paths:

```console
$ cat results/base/results/stats/top_words.tsv
word	count
the	5
skin	4
a	3
rules	3
snake	3
```

## The run record

Each run also writes a record to `results/base/.runs/`:

```console
$ head -n 4 results/base/.runs/*.yaml
schema_version: 1
id: ...
analysis: base
outcome: succeeded
```

The record holds the full configuration the run used, the Git commit (plus a patch if there were uncommitted changes), the Snakemake and Snakemolt versions, and the rule that wrote each output. Months later, you can still tell how a result was made.

Next: [variants that follow their parent](02-variants.md).
