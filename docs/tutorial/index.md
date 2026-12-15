---
title: Tutorial
hide:
  - navigation
  - toc
---

<div class="sm-guide-intro" markdown>

<div markdown>

# Explore a word-count workflow

Which words occur most often in three text files? Build a table, change the counting rules for one analysis and trace both results back to the runs that produced them.

[Set up your terminal](#prepare-your-terminal){ .md-button .md-button--primary }
[Command reference](reference.md){ .md-button }

</div>

<figure class="sm-workflow" aria-labelledby="sample-workflow">
  <figcaption id="sample-workflow">How the example produces a table</figcaption>
  <ol>
    <li><code>count_words</code><span>Count each of three samples separately</span></li>
    <li><code>merge_counts</code><span>Sum the three counts for each word</span></li>
    <li><code>stats_top_words</code><span>Write the five most frequent words</span></li>
  </ol>
</figure>

</div>

## Follow the tutorial

<div class="grid cards sm-lessons" markdown>

-   :material-source-branch:{ .lg } **Build a family of analyses**

    1. [Run your first analysis](01-first-analysis.md)
    2. [Derive a variant and follow its settings](02-variants.md)
    3. [Give one variant its own rule](03-overrides.md)
    4. [Freeze, validate and delete an analysis](04-freeze-and-check.md)

-   :material-file-search-outline:{ .lg } **Work with results**

    5. [Reuse the parent’s completed jobs](05-reuse.md)
    6. [Promote a reviewed change](06-promote.md)
    7. [Find out why two results differ](07-diff-and-trace.md)

-   :material-book-open-page-variant-outline:{ .lg } **Maintain the workflow**

    8. [Generate reference pages from rules](08-docs.md)
    9. [Restore a project after cloning](09-restore.md)
    10. [Adapt the Snakefile to your own inputs](10-workflow-helpers.md)

</div>

Start with the [first analysis](01-first-analysis.md) if Snakemolt is already installed. Use the same terminal for all ten chapters so the files and commits you create carry forward.

## Prepare your terminal

Use a Bash-compatible shell on macOS, Linux or Windows with WSL, Git configured with your commit name and email, and a text editor. The example uses a little Snakemake syntax. Each run uses one core and the input files come with the project.

Create an isolated environment for the tested Snakemake version. These commands use `mamba`. You can substitute `micromamba` or `conda` if that is your environment manager.

<!-- tutorial: skip -->
```bash { .copy title="Run in terminal" }
mamba create -n snakemolt -c conda-forge -c bioconda python=3.12 git snakemake-minimal=9.27.2
```

Activate the environment after it finishes installing. Repeat activation when you open a new terminal.

<!-- tutorial: skip -->
```bash { .copy title="Run in terminal" }
mamba activate snakemolt
```

With the environment active, install Snakemolt. If you have the source checkout open, run this from its directory to follow the version of the code you have locally.

<!-- tutorial: skip -->
```bash { .copy title="Run in terminal" }
python -m pip install -e .
```

For installation directly from the project repository, use the following command instead.

<!-- tutorial: skip -->
```bash { .copy title="Run in terminal" }
python -m pip install "git+https://github.com/molinerisLab/snakemolt"
```

## Read your first example

Copy the command below into the terminal and press Enter. Compare what it prints with the **Expected output** panel. In this guide, `...` in output stands for variable text or omitted lines.

```bash { .copy title="Run in terminal" }
snakemolt --version
```

```output title="Expected output"
snakemolt ...
```

A panel headed **Edit file** gives you a path and the complete contents to save in your editor. Paths are relative to the project you are working in. If the example asks you to inspect a file with `cat`, its contents appear as expected output.

Start chapter 1 in an empty working directory **outside any Git repository**, with the environment still active. Keep the same terminal as you go. The chapters build on the files and commits you create.

[Create your first analysis :material-arrow-right:](01-first-analysis.md){ .md-button .md-button--primary }
