---
chapter: 10
---

# 10. Adapting the Snakefile

Suppose you want each run to tell you which input files it read, and one analysis to produce a sample list alongside the usual summary. You will wire two callbacks into the shared Snakefile, add a target for one analysis and inspect the resulting run record. Work in `demo-clone` from chapter 9.

## Validate inputs and describe them in the run record

Replace the main Snakefile in the clone with the version below. The module, rules and final target come from the original example. The two functions above `setup` are the additions.

```python { .copy title="workflow/Snakefile" }
#: @module: Count sample words and record the selected input files.
from pathlib import Path

import snakemolt


def sample_files(cfg):
    return [str(Path(cfg["data_dir"]) / f"{sample}.txt") for sample in cfg["samples"]]


def check_samples(cfg):
    for filename in sample_files(cfg):
        if not Path(filename).is_file():
            raise ValueError(f"Missing sample file: {filename}")


SM = snakemolt.setup(workflow, config, preflight=check_samples, input_manifest=sample_files)


rule all:
    input:
        SM.targets(["results/stats/top_words.tsv"]),


module stats:
    snakefile: SM.path("modules/stats/workflow/Snakefile")
    config: config


use rule * from stats as stats_*

include: SM.path("rules/count.smk")

for rule_file in SM.override_files():
    include: rule_file

SM.finalize()
```

Both callbacks receive the **resolved configuration**. Pass the function names to `setup` so Snakemolt can call them at the appropriate time.

- `preflight=check_samples` runs after schema validation when Snakemake loads this Snakefile. The schema can check that `samples` is a list of strings. The callback can check whether those files exist from the analysis working directory. Raise an exception with the failing path to stop the run early.
- `input_manifest=sample_files` supplies data for the run record’s `input_manifest` field. Here it returns a list of input paths. A workflow with a sample sheet could return sample IDs and checksums. Choose what to capture explicitly.

The shared Snakefile is tracked. Rebuild its reference and commit it with the code.

```bash { .copy title="Run in terminal" }
snakemolt docs build
git add workflow/Snakefile docs/reference
git commit -qm "Check sample files and record their paths"
```

## Act when a run starts or ends

Snakemake's `onstart:`, `onsuccess:` and `onerror:` work as usual, for example to send a message when a long run ends. Write them in `workflow/Snakefile` or a shared rule file. They apply to every analysis, and `config` holds the settings of the one that is running. A rule file of a single analysis cannot define them.

Snakemolt still records each run. Your `onstart:` runs before the record is opened, so a run that it stops leaves no record. The record is complete before your `onsuccess:` or `onerror:` runs.

## Request a second target for one analysis

Derive a child of `base` and call it `single`. Its sample list will contain only `s1`.

```bash { .copy title="Run in terminal" }
snakemolt derive base single
```

```yaml { .copy title="config/single.yaml" }
parent: base
samples: [s1]
snakemolt:
  targets: [results/sample_names.txt]
```

`SM.targets([...])` takes the project target list and appends the configured extras. Snakemake will therefore request both the top-words table and `results/sample_names.txt`. Give the latter a producer by creating this private rule file.

```python { .copy title="workflow/rules/single.smk" }
#: @module: Extra outputs for the single-sample analysis.

#:
#: @summary: List the samples selected for this analysis
#:
rule sample_names_single:
    output:
        names="results/sample_names.txt",
    params:
        samples=config["samples"],
    shell:
        "printf '%s\\n' {params.samples:q} > {output.names:q}"
```

The `SM.override_files()` loop includes the private rule for `single`. The output path is relative to that analysis’s working directory. `SM.path(...)` is for locating workflow source files such as the shared `count.smk` include. Using it for a result would put the result under the shared workflow directory.

```bash { .copy title="Run in terminal" }
snakemolt docs build
git add config workflow/rules/single.smk docs/reference
git commit -qm "Add a sample list for single"
snakemolt check
```

```output title="Expected output"
...
All analyses resolve, validate and agree with their lineage.
```

## Verify both targets and the manifest

Run the analysis and open its two outputs.

```bash { .copy title="Run in terminal" }
snakemolt run single -c1
```

```bash { .copy title="Run in terminal" }
cat results/single/results/sample_names.txt
head -n 3 results/single/results/stats/top_words.tsv
```

```output title="Expected output"
s1
word	count
THE	3
SKIN	2
```

Read just the manifest field from this analysis’s first run record. It contains the same relative path that the counting rule used to open the input.

```bash { .copy title="Run in terminal" }
python -c 'import sys, yaml; print(yaml.safe_load(open(sys.argv[1]))["input_manifest"])' results/single/.runs/*.yaml
```

```output title="Expected output"
['../../data/s1.txt']
```

## Try a one-run configuration change

Test the preflight callback by asking for a missing sample in a dry run. The single quotes keep the shell from interpreting the brackets. Snakemake passes the list to setup, which applies it after the values from YAML. The custom error should name the file.

<!-- tutorial: fails -->
```bash { .copy title="Run in terminal" }
snakemolt run single -n -c1 --config 'samples=["absent"]'
```

```output title="Expected output"
...
Missing sample file: ../../data/absent.txt
...
```

Now run with a different **existing** sample. The command-line value reaches both the counting rules and the private sample-list rule.

```bash { .copy title="Run in terminal" }
snakemolt run single -c1 --config 'samples=["s2"]'
```

```bash { .copy title="Run in terminal" }
cat results/single/results/sample_names.txt
snakemolt tree
```

```output title="Expected output"
s2
...
├── single  [last run succeeded, divergent]
...
```

Here `divergent` means the last run supplied configuration on the command line. The tracked YAML still selects `s1`. Running `snakemolt run single -c1` again uses that tracked selection. For a change you intend to keep and pass down to other analyses, put it in the analysis YAML and commit it.

Use the [command and Snakefile reference](reference.md) when adapting these examples to another project.
