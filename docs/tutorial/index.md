# Tutorial

In about fifteen minutes you'll build a small project and grow it into several related analyses. Along the way you'll see what Snakemolt adds to a Snakemake workflow. The tutorial assumes you already know Snakemake and Git.

1. [A project and its first analysis](01-first-analysis.md): create a project, add an analysis, run it.
2. [Variants that follow their parent](02-variants.md): derive an analysis and see where each setting comes from.
3. [Changing a rule for one analysis](03-overrides.md): override a shared rule in one analysis only.
4. [Freezing and checking](04-freeze-and-check.md): stop an analysis from following its parent, validate the whole project, and delete an analysis.

The example workflow counts words in three short text files, so every run takes a few seconds and needs no conda environments.

## What you need

- macOS or Linux. On Windows, use [WSL](https://learn.microsoft.com/windows/wsl/).
- Git.
- Python 3.11 or newer, and Snakemake 9.27. Snakemolt pins the Snakemake version it was tested with.

## Install

A separate conda environment keeps Snakemolt's Snakemake version apart from any other you have. These steps use `mamba`; `micromamba` and `conda` take the same arguments.

Create the environment:

<!-- tutorial: skip -->
```bash
mamba create -n snakemolt -c conda-forge -c bioconda python=3.12 git snakemake-minimal=9.27.2
```

Activate it. Do this again in every new terminal:

<!-- tutorial: skip -->
```bash
mamba activate snakemolt
```

Install Snakemolt into it:

<!-- tutorial: skip -->
```bash
pip install "git+https://github.com/warrok97ao/snakemolt"
```

!!! tip "No access to the repository?"
    Snakemolt is not on PyPI or Bioconda yet, and its GitHub repository is private for now, so the command above works only if you have access to it. If you have a copy of the repository, install that instead: `pip install -e path/to/snakemolt`.

Check that the `snakemolt` command works:

```bash
snakemolt --version
```

```output
snakemolt ...
```

## How to read the pages

- Each dark box is a terminal. The lines after `$` are commands: the copy button in the corner copies them, without the `$`. Paste them into your terminal and press Enter.
- The lower, dimmer part of a box shows what you should see. A `...` stands for lines that vary, such as timestamps and paths, or that don't matter here.
- A light box with a file name on top shows a file's whole content: make the file read exactly that.
- Run everything in the same terminal, starting from an empty directory **outside** any Git repository. The pages build on each other.
