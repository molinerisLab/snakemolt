# Snakemolt

**One Snakemake workflow, many related analyses side by side.**

A workflow is rarely run just once. You try a stricter threshold, another aligner, a subset of the samples. Usually that means copying the project folder, or juggling config files and output directories by hand. A few weeks later it's hard to say which result came from which settings.

Snakemolt keeps all of those analyses in one Git repository:

- **One shared workflow.** Every analysis runs the same rules, so a fix reaches all of them.
- **One small config file per analysis**, holding only what differs from its parent. `snakemolt show-config` prints the full configuration and where each value comes from.
- **Analyses form a tree.** A child *derived* from a parent follows the parent's settings until you change them, and can override a shared rule without touching the other analyses.
- **Freeze** an analysis when its results go into a figure: it keeps its configuration and stops following its parent.
- **Every run leaves a record**: the configuration it used, the Git commit, the software versions, and which rule wrote each output.
- **Plain Snakemake underneath.** Each analysis has its own working directory, and `cd results/<analysis> && snakemake` works as usual.

!!! warning "Early development"
    Snakemolt is at version 0.1 and its commands may still change. The [tutorial](tutorial/index.md) is tested against the current code on every change.

[Start the tutorial](tutorial/index.md){ .md-button .md-button--primary }
