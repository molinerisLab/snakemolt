# Command and Snakefile reference

Run project commands from a directory inside the project. Snakemolt searches upward for `snakemolt.toml`. From elsewhere, put the global option before the command, as in `snakemolt -C demo tree` (`--project demo` also works). Use `snakemolt --version` for the installed version and `snakemolt promote --help` for help with a particular command.

The examples below use names from the tutorial. Follow the linked lesson for the starting files, a runnable sequence and the expected result.

## Create and run

| Example | When to use it |
| --- | --- |
| `snakemolt init demo --example` | Scaffold a project in a new or empty directory. Omit `--example` to supply your own workflow. `--name NAME` sets the project name. [Create a project](01-first-analysis.md#create-the-project) |
| `snakemolt new base` | Create an independent root analysis over the defaults, its private YAML and its working directory. [Add an analysis](01-first-analysis.md#add-an-analysis) |
| `snakemolt derive base long_words` | Start a live child with the parent's effective settings and a fresh working directory. The private YAML and the lineage baseline belong in Git. [Derive a child](02-variants.md#derive-a-child) |
| `snakemolt run base -c1` | Run Snakemake with the shared Snakefile and `base` working directory. Append options such as `-n` for a dry run or a target such as `results/count/s1.counts.tsv` to request one output. A run with Snakemake `--config` or `--configfile` overrides applies those values last and records the divergence. [Run the workflow](01-first-analysis.md#run-it) |
| `snakemolt restore base` | Recreate entry-point links for an existing analysis after cloning. Supply more names or omit names for every analysis. Its next run produces the missing results. [Restore a checkout](09-restore.md) |

## Change an analysis

| Example | What changes |
| --- | --- |
| `snakemolt override no_stopwords count_words` | Adds a private rule stub. Fill in the `with:` directives that differ and commit the rule file. [Change a rule input](03-overrides.md#override-a-rule) |
| `snakemolt override no_stopwords stats_top_words --script` | Copies the rule’s effective local script and writes its manifest entry. Edit the new script and commit both files. [Edit a private script](03-overrides.md#override-a-rules-script-privately) |
| `snakemolt derive base top10 --copy` | Seed a child with independent copies of eligible outputs and metadata. Select `--reuse-results` for reflinks or `--hardlink` for shared files. Add `--dry-run` to any reuse mode to inspect the transfer first. [Choose a reuse method](05-reuse.md#see-what-reuse-would-take) |
| `snakemolt freeze long_words` | Snapshot effective settings and inherited private rules and scripts. Later parent settings stop propagating across this edge. [Freeze an analysis](04-freeze-and-check.md#freeze-an-analysis) |
| `snakemolt promote top10 --preview` | Plan full promotion into the immediate parent. Review conflicts before applying. Full promotion freezes the child. `--accept-conflicts` accepts the child's conflicting settings and certain competing overrides. [Work through a conflict](06-promote.md#when-the-parent-changed-too) |
| `snakemolt promote C --to A --rule stats_top_words` | Selectively transfer a whole owned rule to a live ancestor. Use `--config /count/min_length` for an owned value or `--script stats_top_words` for an owned script. Selectors can be combined or repeated. Use `--preview` before applying. The child stays live. [Select the changes to transfer](06-promote.md#selective-promotion) |
| `snakemolt delete no_stopwords` | Remove a leaf analysis’s tracked definition and private implementation. Add `--workdir` to delete local outputs and run records as well. A live child must be frozen or deleted first. [Delete an analysis](04-freeze-and-check.md#delete-an-analysis) |

## Inspect and document

| Example | What to look for |
| --- | --- |
| `snakemolt tree` | Live family relationships, frozen origins and the last local run status. [Read the tree](02-variants.md#see-where-each-value-comes-from) |
| `snakemolt show-config long_words` | The resolved YAML with an origin beside each value. `--plain` omits those annotations. [Follow a setting](02-variants.md#see-where-each-value-comes-from) |
| `snakemolt check` | Project-wide configuration, rule, script and lineage problems. Errors give a failing exit status. [Diagnose a validation error](04-freeze-and-check.md#check-the-whole-project) |
| `snakemolt diff base top10` | Differences between the two current definitions. Add `--recorded` for their last runs, or pass two output paths to compare those files’ recorded writers. [Compare analyses and results](07-diff-and-trace.md) |
| `snakemolt trace results/top10/results/count/s1.counts.tsv` | Writer state, rule, run and commit. A reused output can lead back to a writer in the parent. [Read a trace](07-diff-and-trace.md#trace-a-result) |
| `snakemolt docs build` | Regenerate reference pages from `#:` comments. Review and commit the resulting changes. [Rebuild the reference](08-docs.md#rebuild-it) |
| `snakemolt docs check` | Check annotations and report stale pages. A failing check names the problem so you can correct the source and rebuild. [Check a documentation edit](08-docs.md#change-a-comment) |

## Snakefile helpers in declaration order

| Call | Input and result |
| --- | --- |
| `SM = snakemolt.setup(workflow, config)` | Pass the Snakemake objects available at the top of the Snakefile. Setup fills `config` with validated effective settings and returns the context used below. Optional keyword arguments `preflight` and `input_manifest` take functions of the resolved config. [Implement both callbacks](10-workflow-helpers.md#validate-inputs-and-describe-them-in-the-run-record) |
| `SM.targets(["results/stats/top_words.tsv"])` | Returns a list combining project targets with configured extras for the analysis. Use it as the input of `rule all`. [Add a private target](10-workflow-helpers.md#request-a-second-target-for-one-analysis) |
| `SM.path("rules/count.smk")` | Returns a path under the real `workflow/` directory. Use it to load rules, modules or shared scripts from an analysis working directory. [Read the Snakefile](01-first-analysis.md#whats-in-it) |
| `SM.override_files()` | Returns applicable private rule-file paths in inheritance order. Include each file after loading the shared rules. [Follow a private rule](03-overrides.md#override-a-rule) |
| `SM.finalize()` | Call at the end of the main Snakefile after all rules and overrides are loaded. It activates effective rule versions and scripts and installs the run-record hooks. [Inspect the resulting record](10-workflow-helpers.md#verify-both-targets-and-the-manifest) |
