# @@PROJECT@@

A [Snakemolt](@@SNAKEMOLT_REPO@@) project: one shared Snakemake workflow, one
working directory per analysis.

```bash
snakemolt new <analysis>              # a new analysis over config/defaults.yaml
snakemolt derive <parent> <child>     # a variant that follows its parent
snakemolt run <analysis> -c 4         # or: cd results/<analysis> && snakemake -c 4
snakemolt show-config <analysis>      # effective settings and where each comes from
snakemolt tree                        # lineage of all analyses
snakemolt restore                     # after a clone: create the analyses' working directories
```

- `config/defaults.yaml` holds every default; `config/<analysis>.yaml` only what differs.
- `workflow/rules/<analysis>.smk` holds an analysis's rule overrides (`snakemolt override`).
- `results/<analysis>/` is the analysis's working directory (not tracked: in a fresh clone, `snakemolt restore` creates them, empty).
