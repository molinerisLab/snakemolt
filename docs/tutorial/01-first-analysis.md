---
chapter: 1
---

# 1. A project and its first analysis

## Create the project

Create a project called `demo`. The `--example` option adds a small workflow to try things on:

```bash
snakemolt init demo --example
```

```output
Created Snakemolt project 'demo' in .../demo with the example workflow.
Created a Git repository.

Next:
  cd demo
  git add -A && git commit -m 'Snakemolt project skeleton'
  snakemolt new <analysis>
```

Go into the project:

```bash
cd demo
```

Save the new files in Git:

```bash
git add -A
git commit -qm "Snakemolt project skeleton"
```

!!! note "Why commit so often?"
    A Snakemolt project is a Git repository. Snakemolt never commits for you, but the commands that derive, freeze or delete analyses refuse to work on files with uncommitted changes, and every run records the commit it ran from. So the tutorial commits after each step. `-q` only keeps Git quiet.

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

The workflow is ordinary Snakemake. Look at its main file:

```bash
cat workflow/Snakefile
```

```output
#: @module: Project entry point: loads Snakemolt, imports the modules, defines the targets.
import snakemolt

SM = snakemolt.setup(workflow, config)


rule all:
    input:
        SM.targets(["results/stats/top_words.tsv"]),


# Modules: one per stage (local directory or optional git submodule). Direct edits are project-wide.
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

Snakemolt adds `snakemolt.setup()` at the top, `SM.finalize()` at the end, and a few helpers in between: `SM.targets()` for the targets, `SM.path()` for paths under `workflow/`, and the loop over `SM.override_files()` that includes the analyses' rule overrides. The rest is ordinary rules, includes and modules. The `#:` comments document the workflow; `snakemolt docs build` turns them into reference pages.

Every setting the workflow reads has a default in `config/defaults.yaml`:

```bash
cat config/defaults.yaml
```

```output
# Every project-wide default of the project, including each module's section.
# Analyses override these privately in config/<analysis>.yaml.

# Input text files, one per sample: <data_dir>/<sample>.txt (relative to results/<analysis>/).
data_dir: ../../data
samples: [s1, s2, s3]

count:
  min_length: 1        # words shorter than this are not counted

stats:                 # module workflow/modules/stats
  top_n: 5             # how many words the summary keeps
```

## Add an analysis

An analysis is one configuration of the workflow, with its own results. Create one called `base`:

```bash
snakemolt new base
```

```output
Created analysis 'base': config/base.yaml and results/base/.

Suggested commit (snakemolt never commits):
  git add config/base.yaml && git commit -m 'New analysis base'
```

Look at its configuration file:

```bash
cat config/base.yaml
```

```output
# Analysis base: only the settings that differ from config/defaults.yaml.
```

It has no settings yet, so `base` uses every default. An analysis's file only ever lists what differs.

Commit it:

```bash
git add config/base.yaml
git commit -qm "New analysis base"
```

## Run it

Run the workflow for `base`, on one core:

```bash
snakemolt run base -c1
```

```output
...
6 of 6 steps (100%) done
...
```

`snakemolt run base` runs Snakemake in the analysis's *working directory*, `results/base/`. Every argument after the analysis name, here `-c1`, goes to Snakemake.

You can also run Snakemake yourself, because the working directory holds everything Snakemake needs. Look inside it:

```bash
ls results/base
```

```output
config.yaml
results
workflow
```

`config.yaml` and `workflow` are links back into the project:

```bash
readlink results/base/config.yaml results/base/workflow
```

```output
../../config/base.yaml
../../workflow
```

So `cd results/base && snakemake -c1` does the same as `snakemolt run base -c1`. Every analysis runs the same workflow code, and each reads its own configuration.

The workflow's output paths, such as `results/stats/top_words.tsv`, are relative to the working directory. So each analysis's results stay apart, and no rule needs the analysis name in its paths. Look at the result:

```bash
cat results/base/results/stats/top_words.tsv
```

```output
word	count
the	5
skin	4
a	3
rules	3
snake	3
```

## The run record

Each run also writes a record to `results/base/.runs/`. Show its first lines:

```bash
head -n 4 results/base/.runs/*.yaml
```

```output
schema_version: 1
id: ...
analysis: base
outcome: succeeded
```

The record holds the full configuration the run used, the Git commit (plus a patch if there were uncommitted changes), the Snakemake and Snakemolt versions, and the rule that wrote each output. Months later, you can still tell how a result was made.

Next: [variants that follow their parent](02-variants.md).
