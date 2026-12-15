---
hide:
  - navigation
  - toc
---

<!-- The example below must be one the tutorial runs and checks (tests/tutorial/test_examples.py). -->

<div class="sm-hero" markdown>

<div class="sm-hero__text" markdown>

# One Snakemake workflow, many related analyses side by side

Try a stricter threshold, another aligner or a subset of the samples without copying the project. Snakemolt keeps every variant in one Git repository, shows where each setting comes from, and records what produced each result.

[Start the tutorial](tutorial/index.md){ .md-button .md-button--primary }
[View on GitHub](https://github.com/molinerisLab/snakemolt){ .md-button }

</div>

<div class="sm-hero__demo" markdown>

```bash { .copy title="Run in terminal" }
snakemolt tree
```

```output title="Expected output"
base  [last run succeeded]
├── long_words  [frozen, last run succeeded]
└── no_stopwords  [last run succeeded]
```

</div>

</div>

<div class="grid cards sm-features" markdown>

-   :material-source-branch:{ .lg } **Variants that follow their parent**

    ---

    A child analysis holds only the settings it changes. `snakemolt show-config` prints every value and where it comes from.

    [:octicons-arrow-right-24: Chapter 2](tutorial/02-variants.md)

-   :material-file-replace-outline:{ .lg } **A rule changed for one analysis**

    ---

    Override a shared rule in one analysis. The shared workflow and the other analyses don't change.

    [:octicons-arrow-right-24: Chapter 3](tutorial/03-overrides.md)

-   :material-snowflake:{ .lg } **Freeze what went into a figure**

    ---

    A frozen analysis keeps its full configuration and stops following its parent. `snakemolt check` validates every analysis.

    [:octicons-arrow-right-24: Chapter 4](tutorial/04-freeze-and-check.md)

-   :material-history:{ .lg } **A record of every run**

    ---

    Each run records the configuration it used, the Git commit, the software versions and which rule wrote each output.

    [:octicons-arrow-right-24: Chapter 1](tutorial/01-first-analysis.md#the-run-record)

</div>

## Why Snakemolt

A workflow is rarely run just once. Usually each variant means copying the project folder, or juggling config files and output folders by hand, and a few weeks later it's hard to say which result came from which settings.

With Snakemolt:

- **every analysis runs the same shared rules**, so a fix reaches all of them;
- **each analysis has its own working directory** under `results/`, where plain `snakemake` works as usual;
- **the tutorial on this site is tested**: every command in it runs against the current code, on Linux and macOS, before the site is published.

[Start the tutorial](tutorial/index.md){ .md-button .md-button--primary }
