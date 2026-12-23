<p align="center"><img src="docs/assets/logo.png" width="72" alt=""></p>

<h1 align="center">Snakemolt</h1>

<p align="center"><b>One Snakemake workflow, many related analyses side by side.</b></p>

<p align="center">
  <a href="https://molinerislab.github.io/snakemolt/tutorial/"><b>Tutorial</b></a> ·
  version 0.1, in early development: commands may still change
</p>

Try a stricter threshold, another aligner or a subset of the samples without copying the project. Snakemolt keeps every variant in one Git repository:

- **One shared workflow per checkout.** Analyses in the same checkout share base rules, so a direct edit to shared files under `workflow/` or `config/defaults.yaml` reaches all of them.
- **One small config file per analysis**, holding only what differs from its parent. `snakemolt show-config` prints the full configuration and where each value comes from.
- **Analyses form a tree.** A child follows its parent's settings until you change them, can override a shared rule (`snakemolt override <A> <rule>`), or can copy a rule's script privately (`snakemolt override <A> <rule> --script`) without touching other analyses or shared files.
- **Selective or full promotion.** Send a single reviewed setting (`--config`) back to any strict live ancestor (`--to`) while the child stays live and its other changes stay private, or run `snakemolt promote <child>` without selectors to move all changes, including rules and private scripts, into the immediate parent and freeze the child.
- **Freeze** an analysis when its results go into a figure: it keeps its full configuration, inherited rule overrides, and materialized copies of inherited private scripts, and stops following its parent.
- **Executed runs leave a record** (unless `--no-hooks` is passed): the configuration used, the Git commit, the software versions, and which rule wrote each output.
- **[Workspaces](docs/tutorial/09-restore.md#try-a-change-in-a-workspace)** let you try a change to shared code, such as a script or a module, in a second copy of the project with its own results. `snakemolt workspace add trial base` creates one, `snakemolt save` commits your changes, and `snakemolt workspace keep` or `remove` brings everything back or discards it. You need no Git commands.
- **[Other checkouts](docs/tutorial/09-restore.md#use-another-checkout-yourself)** of the project, clones or Git worktrees, can supply verified results to `derive --from` and `restore --from`.
- **Plain Snakemake underneath.** Each analysis has its own working directory under `results/`, where `snakemake` works as usual.

## A quick look

<!-- Every command and output below comes from the tutorial; tests/tutorial/test_examples.py checks it. -->

Create a project with the example workflow and a first analysis, and run it:

```bash
snakemolt init demo --example
cd demo
git add -A
git commit -qm "Snakemolt project skeleton"
snakemolt new base
git add config/base.yaml
git commit -qm "New analysis base"
snakemolt run base -c1
```

Derive a variant of `base`:

```bash
snakemolt derive base long_words
```

Its config file holds only what differs from `base`. Edit `config/long_words.yaml` so that it reads:

```yaml
parent: base
# Settings of long_words that differ from base:
count:
  min_length: 4
```

Commit it, then look at the configuration a run of `long_words` will see:

```bash
git add config
git commit -qm "Derive long_words from base"
```

```bash
snakemolt show-config long_words
```

**Expected output**

```output
# long_words: live, parent base; chain: base > long_words
data_dir: ../../data  # defaults
samples: [s1, s2, s3]  # defaults
count:
  min_length: 4  # this analysis
stats:
  top_n: 5  # defaults
```

Show the analysis tree.

```bash
snakemolt tree
```

**Expected output**

```output
base  [last run succeeded]
└── long_words  [never run]
```

To browse the commands and read a guide to each, run `snakemolt` alone in a terminal.

The [tutorial in this checkout](docs/tutorial/index.md) walks through private rules and scripts, reuse, promotion, tracing results, generated documentation, restoring a clone and adapting the Snakefile. The [command and Snakefile reference](docs/tutorial/reference.md) links each operation to a worked example.

## Install

Snakemolt needs macOS or Linux (on Windows, WSL), Git, Python 3.11 or newer and Snakemake 9.27. A separate conda environment keeps its Snakemake version apart from any other you have:

<!-- tutorial: skip -->
```bash
mamba create -n snakemolt -c conda-forge -c bioconda python=3.12 git snakemake-minimal=9.27.2
```

<!-- tutorial: skip -->
```bash
mamba activate snakemolt
```

<!-- tutorial: skip -->
```bash
pip install "git+https://github.com/molinerisLab/snakemolt"
```

Snakemolt is not on PyPI or Bioconda yet.

## Development

```text
src/snakemolt/   the package and the `snakemolt` command
tests/           unit, integration and filesystem tests; tests/tutorial runs the tutorial
docs/            the tutorial site (MkDocs); docs/design/ holds design notes and is not published
```

<!-- tutorial: skip -->
```bash
micromamba create -n snakemolt-dev -f environment-dev.yaml
```

<!-- tutorial: skip -->
```bash
micromamba activate snakemolt-dev
```

<!-- tutorial: skip -->
```bash
pip install -e . --no-deps
```

<!-- tutorial: skip -->
```bash
pytest
```

Every push runs the tests, and runs every command of the tutorial on Linux and macOS. The site is published from `main` only when the tutorial passes on both.
