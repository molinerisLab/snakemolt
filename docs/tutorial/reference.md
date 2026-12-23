# Command and Snakefile reference

Run project commands from a directory inside the project. Snakemolt searches upward for `snakemolt.toml`. From elsewhere, put the global option before the command, as in `snakemolt -C demo tree` (`--project demo` also works). Use `snakemolt --version` for the installed version and `snakemolt promote --help` for a guide to a particular command and its options. Run `snakemolt` alone to open a menu of all commands with a guide to each. Choose a command and answer its questions. Snakemolt then shows the full command and runs it only if you answer `y`. The menu needs a terminal of at least 70x22. When input or output is not a terminal, as in most CI, `snakemolt` alone prints an error and exits with status 2.

The examples below use names from the tutorial. Follow the linked lesson for the starting files, a runnable sequence and the expected result.

## Create and run

| Example | When to use it |
| --- | --- |
| `snakemolt init demo --example` | Scaffold a project in a new or empty directory. Omit `--example` to supply your own workflow. `--name NAME` sets the project name. [Create a project](01-first-analysis.md#create-the-project) |
| `snakemolt new base` | Create an independent root analysis over the defaults, its private YAML and its working directory. [Add an analysis](01-first-analysis.md#add-an-analysis) |
| `snakemolt derive base long_words` | Start a live child with the parent's effective settings and a fresh working directory. The private YAML and the lineage baseline belong in Git. [Derive a child](02-variants.md#derive-a-child) |
| `snakemolt run base -c1` | Run Snakemake with the shared Snakefile and `base` working directory. Append options such as `-n` for a dry run or a target such as `results/count/s1.counts.tsv` to request one output. A run with Snakemake `--config` or `--configfile` overrides applies those values last and records the divergence. `--replace-workflow-config` and `--persistence-backend db` are refused, because Snakemolt relies on the resolved configuration and on Snakemake's lock and metadata files. [Run the workflow](01-first-analysis.md#run-it) |
| `snakemolt restore base` | Recreate entry-point links for an existing analysis after cloning. Supply more names or omit names for every analysis. Its next run produces the missing results. If a lifecycle command was killed, `run`, `check` and `tree` say so. They also say whether `snakemolt restore` will finish it or, if its files were only partly written, undo it. If you edited one of those files since, `restore` changes nothing and names the file, so that you can keep your version. [Restore a checkout](09-restore.md) |
| `snakemolt restore long_words --from ../demo-clone --copy` | Seed the same analysis from another checkout. All selected working directories must be absent. Omit names to restore all analyses together. [Worktree example](09-restore.md#use-another-checkout-yourself) |
| `snakemolt derive long_words trial --from ../demo-clone --reuse-results --dry-run` | Preview a child using the local parent definition and verified results from another worktree or clone. Remove `--dry-run` to create it. [Preview a transfer](09-restore.md#use-another-checkout-yourself) |

For `derive`, `restore` and `workspace add`, choose one of `--reuse-results` (reflink), `--copy` (independent copy) or `--hardlink` (in-place writes affect both). A reuse mode is required with `--from DIR` or `--dry-run`. For `restore`, reuse requires a different source checkout. For `derive`, the default source is the current checkout. Cross-checkout reuse skips results with changed or unverifiable external inputs and their dependents. An input above 1 MB, for which Snakemake records no checksum, must be the same file or have the same content as in the source, and must not have changed there since the results were made.

## Change an analysis

| Example | What changes |
| --- | --- |
| `snakemolt override no_stopwords count_words` | Adds a private rule stub. Fill in the `with:` directives that differ and commit the rule file. [Change a rule input](03-overrides.md#override-a-rule). Threads, resources, groups, `--batch` and `--consider-ancient` given for `count_words` in a profile or on the command line also apply to the override. [Set cluster resources](03-overrides.md#threads-and-cluster-resources) |
| `snakemolt override no_stopwords stats_top_words --script` | Copies the rule’s effective local script and writes its manifest entry. Edit the new script and commit both files. [Edit a private script](03-overrides.md#override-a-rules-script-privately) |
| `snakemolt derive base top10 --copy` | Seed a child with independent copies of eligible outputs and metadata. Select `--reuse-results` for reflinks or `--hardlink` for shared files. Add `--dry-run` to any reuse mode to inspect the transfer first. [Choose a reuse method](05-reuse.md#see-what-reuse-would-take) |
| `snakemolt freeze long_words` | Snapshot effective settings and inherited private rules and scripts. Later parent settings stop propagating across this edge. [Freeze an analysis](04-freeze-and-check.md#freeze-an-analysis) |
| `snakemolt promote top10 --preview` | Plan full promotion of settings, rules and private scripts into the immediate parent. Review conflicts before applying. Full promotion freezes the child. `--accept-conflicts` accepts the child's conflicting settings and certain competing overrides. A constant or helper function that another rule file defines differently always stops the promotion. [Choose names](03-overrides.md#constants-and-helper-functions). [Work through a conflict](06-promote.md#when-the-parent-changed-too) |
| `snakemolt promote C --to A --config /count/min_length` | Selectively transfer a setting that `C` owns to a live ancestor (default: the immediate parent). Repeat `--config` to move several. Use `--preview` before applying. The child stays live. Rules and scripts move with full promotion or [by hand](06-promote.md#move-one-rule-or-script). [Select the settings to transfer](06-promote.md#selective-promotion) |
| `snakemolt delete no_stopwords` | Remove a leaf analysis’s tracked definition and private implementation. Add `--workdir` to delete local outputs and run records as well. A live child must be frozen or deleted first. Like every command that changes or reuses an analysis, it refuses while Snakemake is running there. A run started with `--nolock` is recognised by its run record, on the computer it runs on. [Delete an analysis](04-freeze-and-check.md#delete-an-analysis) |

## Save, and try changes in a workspace

A workspace is a second copy of the project in `worktrees/<name>/`, on the Git branch `workspace/<name>`, with its own results. Use one to try a change to shared code, such as a script or a module. [Work through an example](09-restore.md#try-a-change-in-a-workspace). `save` and `workspace keep` are the only commands that add commits to a branch. Each command shows the Git commands that change something.

| Example | What happens |
| --- | --- |
| `snakemolt save -m "Trim adapters"` | List every changed and new file that Git does not ignore, then commit them all. It works in the main project and in a workspace. Add `--dry-run` to only list them. |
| `snakemolt workspace add trial base` | Create the workspace `trial` with the results of `base`, copied on write. Use `--copy` or `--hardlink` where the filesystem cannot do that. Name several analyses, or none to start without results. If the branch `workspace/trial` exists, here or on a remote, the workspace continues it. |
| `snakemolt workspace list` | Show each workspace and what is left to keep. `snakemolt tree` shows the same list below the analyses. If you moved or copied the project folder, both also reconnect its workspaces to Git. |
| `snakemolt workspace keep trial` | Bring the workspace's commits into the main project, and move the results of the analyses that were run in it. With `--replace`, they take the place of existing results, which are set aside in the workspace as `results/base.replaced`. If `results` is a link, or on another disk, it prints the commands that copy the results instead. Add `--dry-run` to preview. [Keep or discard a change](09-restore.md#keep-or-discard-the-change) |
| `snakemolt workspace remove trial` | Delete the folder, and the branch if the main project has all its commits. |

Run the `workspace` commands in the main project, at the root of its Git repository. They refuse to lose work:

- `save` stops if a file is above 10 MB (`--allow-large` saves it anyway), a folder is a Git repository of its own, a merge has unresolved conflicts, `results` is a link that Git would track, or Git does not know your name and email.
- `workspace add` and `workspace keep` need the main project to have no unsaved changes.
- `workspace keep` also stops if the workspace has unsaved changes, an analysis is running, the main project has commits that the workspace lacks, or results exist already and `--replace` is missing. Results of an analysis whose last run failed or was interrupted never replace existing ones. An interrupted `keep` can be repeated.
- `workspace remove` stops if the workspace has unsaved changes or a running analysis. It also stops if results or ignored files exist only there, and names them. `keep` does not bring files of an analysis that was not run in the workspace, or was run with `--no-hooks`: copy those by hand. `--discard-results` deletes everything.

Files that Git ignores under `data/` are linked from the main project into the workspace. Editing one in place changes it for both. To link other paths, list them all in `snakemolt.toml`:

```toml
[workspace]
link = ["data", "references"]
```

If you change an input above 1 MB that Git tracks, the rules that read it run again after `keep`, because Snakemake compares such files only by time. `keep` names these files.

`new`, `derive` and `restore` in the workspace link files that appeared later. If you put your own file in the place of a link, `keep` does not bring it back, but names it.

## Inspect and document

| Example | What to look for |
| --- | --- |
| `snakemolt tree` | Live family relationships, frozen origins and the last local run status. [Read the tree](02-variants.md#see-where-each-value-comes-from) |
| `snakemolt show-config long_words` | The resolved YAML with an origin beside each value. `--plain` omits those annotations. [Follow a setting](02-variants.md#see-where-each-value-comes-from) |
| `snakemolt check` | Project-wide configuration, rule, script and lineage problems. Errors give a failing exit status. Warnings do not, for example when an analysis [redefines a constant](03-overrides.md#constants-and-helper-functions) that inherited rules may read. [Diagnose a validation error](04-freeze-and-check.md#check-the-whole-project) |
| `snakemolt diff base top10` | Differences between the two current definitions. Add `--recorded` for their last runs, or pass two output paths to compare what those files were made from: settings, rules, scripts and input files, not their contents. [Compare analyses and results](07-diff-and-trace.md) |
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
| `SM.finalize()` | Call at the end of the main Snakefile after all rules and overrides are loaded. It activates effective rule versions and scripts and records each run, next to any `onstart:`, `onsuccess:` and `onerror:` of your own. [Act when a run starts or ends](10-workflow-helpers.md#act-when-a-run-starts-or-ends). [Inspect the resulting record](10-workflow-helpers.md#verify-both-targets-and-the-manifest) |

## Modules and Git submodules

A module is an ordinary folder of the project, such as `workflow/modules/stats/`, tracked in the project's repository. Git submodules are not supported: a commit of the project would contain only a reference to the module, not the files that a run used. If the repository contains one, `run`, `check` and the commands that change analyses stop and name the folder.

A folder downloaded with `git clone` becomes a submodule as soon as you `git add` it, because it has a `.git` of its own. To track its files in the project instead:

1. If the folder is empty, fill it with `git submodule update --init`.
2. Run `git rm --cached <folder>`.
3. Delete `<folder>/.git`, and the submodule's entry in `.gitmodules` if there is one. This removes the module's own history from the project, so keep its original repository.
4. Run `git add <folder>` and commit, together with `.gitmodules` if you changed it.
