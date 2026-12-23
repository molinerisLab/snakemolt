---
chapter: 1
---

# 1. A project and its first analysis

A *project* holds the workflow and data. An *analysis* gives that workflow settings and a place to write its results. In this chapter you will make one of each and open the resulting word-count table.

## Create the project

Run `init` once for a new project directory. Here `demo` is the directory name and `--example` adds three samples and the rules that process them. Omit the flag for an empty workflow skeleton. You can set a different project name with `--name`.

```bash { .copy title="Run in terminal" }
snakemolt init demo --example
```

```output title="Expected output"
Created Snakemolt project 'demo' in .../demo with the example workflow.
Created a Git repository.

Next:
  cd demo
  git add -A && git commit -m 'Snakemolt project skeleton'
  snakemolt new <analysis>
```

The lines under `Next` are suggestions printed by Snakemolt. Carry out the steps below, beginning with entering the directory.

```bash { .copy title="Run in terminal" }
cd demo
```

Save the new files in Git:

```bash { .copy title="Run in terminal" }
git add -A
git commit -qm "Snakemolt project skeleton"
```

!!! note "Why commit so often?"
    A Snakemolt project is a Git repository. Snakemolt commits only when you run `snakemolt save`, but the commands that derive, freeze or delete analyses refuse to work on files with uncommitted changes, and every run records the commit it ran from. So the tutorial commits after each step. `-q` only keeps Git quiet.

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

```bash { .copy title="Run in terminal" }
cat workflow/Snakefile
```

```output title="Expected output"
#: @module: Project entry point: loads Snakemolt, imports the modules, defines the targets.
import snakemolt

SM = snakemolt.setup(workflow, config)


rule all:
    input:
        SM.targets(["results/stats/top_words.tsv"]),


# Modules: one per stage, each in an ordinary folder. Direct edits are project-wide.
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

Read the Snakefile from top to bottom. Snakemake evaluates these declarations before it runs a job.

| Where | What happens in this example |
| --- | --- |
| `SM = snakemolt.setup(workflow, config)` | Finds the project from the Snakefile and the analysis from its working directory. It checks version pins, resolves the analysis settings and validates them against the project and module schemas. Rules below can now read the effective values from `config`. |
| `rule all` and `SM.targets([...])` | Ask for the final summary table. The helper also includes extra output paths listed in the analysis setting `snakemolt.targets`. Snakemake works backward from those outputs to find jobs. |
| `module stats` and `use rule * from stats as stats_*` | Load the local module with the resolved configuration. Its rule `top_words` becomes `stats_top_words` in the project. This is the name you will use to override or trace it. |
| `SM.path("rules/count.smk")` | Locates shared code under the project's real `workflow/` directory, even while a job runs inside an analysis. The same helper locates the module Snakefile above. |
| `for _f in SM.override_files()` | Includes applicable private rule files in inheritance order, starting with the oldest active ancestor. A new root analysis starts with none. |
| `SM.finalize()` | After the includes, selects the effective rule versions, binds any private scripts and registers the hooks that record runs. |

The `#:` lines document the rules. You will turn one of these comments into a reference page in [chapter 8](08-docs.md).

Every setting the workflow reads has a default in `config/defaults.yaml`:

```bash { .copy title="Run in terminal" }
cat config/defaults.yaml
```

```output title="Expected output"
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

Create a root analysis named `base`. The name becomes both the YAML filename stem and the working directory name. Use ASCII letters, digits and underscores, beginning with a letter. The names `defaults` and `lineage` are reserved.

```bash { .copy title="Run in terminal" }
snakemolt new base
```

```output title="Expected output"
Created analysis 'base': config/base.yaml and results/base/.

Suggested commit (or 'snakemolt save -m MESSAGE' to commit every change):
  git add config/base.yaml && git commit -m 'New analysis base'
```

Look at its configuration file:

```bash { .copy title="Run in terminal" }
cat config/base.yaml
```

```output title="Expected output"
# Analysis base: only the settings that differ from config/defaults.yaml.
```

It has no settings yet, so `base` uses every default. For a live analysis, this is where you put settings it owns.

Commit it:

```bash { .copy title="Run in terminal" }
git add config/base.yaml
git commit -qm "New analysis base"
```

## Run it

Preview the jobs with Snakemake’s `-n` (dry run). The output lists one count per sample, a merge, a summary and the target rule. A dry run lets you inspect the plan before any output is written.

```bash { .copy title="Run in terminal" }
snakemolt run base -n -c1
```

```output title="Expected output"
...
count_words ...
...
stats_top_words ...
...
```

Run the workflow for `base` on one core.

```bash { .copy title="Run in terminal" }
snakemolt run base -c1
```

```output title="Expected output"
...
6 of 6 steps (100%) done
...
```

`snakemolt run base` runs Snakemake in the analysis's *working directory*, `results/base/`. Put Snakemake options and targets after the analysis name. Snakemolt supplies the Snakefile and working directory itself.

You can also run Snakemake yourself, because the working directory holds everything Snakemake needs. Look inside it:

```bash { .copy title="Run in terminal" }
ls results/base
```

```output title="Expected output"
config.yaml
results
workflow
```

`config.yaml` and `workflow` are links back into the project:

```bash { .copy title="Run in terminal" }
readlink results/base/config.yaml
readlink results/base/workflow
```

```output title="Expected output"
../../config/base.yaml
../../workflow
```

So `cd results/base && snakemake -c1` does the same as `snakemolt run base -c1`. Every analysis runs the same workflow code, and each reads its own configuration.

The workflow's output paths, such as `results/stats/top_words.tsv`, are relative to the working directory. So each analysis's results stay apart, and no rule needs the analysis name in its paths. Look at the result:

```bash { .copy title="Run in terminal" }
cat results/base/results/stats/top_words.tsv
```

```output title="Expected output"
word	count
the	5
skin	4
a	3
rules	3
snake	3
```

The first row means that `the` appeared five times across the three samples. `count_words` builds one table per sample in `results/base/results/count/`, `merge_counts` adds the counts by word, and `stats_top_words` sorts by descending count, breaks ties alphabetically and keeps the first five rows.

## The run record

With hooks enabled, an executed run writes a record to `results/base/.runs/`. Show its first lines:

```bash { .copy title="Run in terminal" }
head -n 4 results/base/.runs/*.yaml
```

```output title="Expected output"
schema_version: 1
id: ...
analysis: base
outcome: succeeded
```

The record holds the full configuration the run used, the Git commit (plus a patch if there were uncommitted changes), the Snakemake and Snakemolt versions, and the rule that wrote each output. Months later, you can still tell how a result was made.

Next: [variants that follow their parent](02-variants.md).
