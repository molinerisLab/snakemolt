<!-- tutorial: not-tested -->

# Not in the tutorial yet

The tutorial covers Snakemolt's main commands. The ones below work, and the test suite covers them, but no chapter shows them yet. `snakemolt <command> --help` describes each one.

- **Working directories after a clone.** `results/` is not tracked by Git, so a fresh clone has the analyses' configurations but none of their working directories. `snakemolt restore` recreates them, for every analysis or for the ones you name.
- **Promoting rule overrides.** [Chapter 6](06-promote.md) promotes a setting. A child's rule overrides move the same way, renamed from `..._<child>` to `..._<parent>`. When the child's override extends one that the parent itself defines, `promote` stops and the two `with:` blocks have to be merged by hand.
- **Sharing results through hard links.** [Chapter 5](05-reuse.md) uses `--copy` and explains reflinks. `derive --hardlink` saves the space of a copy on any local filesystem, at the price of two analyses sharing each file.

Each project made with `snakemolt init` also has notes in `docs/guides/index.md`: what reuse transfers, what makes Snakemake rerun a job, and how to restore the exact code of a recorded run.
