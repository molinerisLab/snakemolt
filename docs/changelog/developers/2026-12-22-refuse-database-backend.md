# `--persistence-backend db` is refused

With this backend Snakemake 9.27 keeps locks, metadata and incomplete markers in a database instead of `.snakemake/`. Snakemolt reads those files, so `delete --workdir` removed the directory of a running analysis, run records had no writers, `trace` had no evidence and reuse transferred nothing. `layer.setup` now stops at load, on the command line and from a profile. Supporting it would mean reading a second private storage format.
