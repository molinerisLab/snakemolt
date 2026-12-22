# Per-rule Snakemake settings reach overrides

Snakemake looks up `--set-threads`, `--set-resources`, `--consider-ancient`, `--groups` and `--batch` by rule name, so entries for a shared rule were ignored for its overrides (`count_words_c`).

- `OverridePlan.pass_on_settings` copies each entry along the chain, following the rule each version extends. An entry for the override itself wins, and resources are merged one by one.
- `Context._pass_on_rule_settings` applies it to threads, resources and ancient inputs in `setup()`, before Snakemake creates any rule.
- `Context._pass_on_dag_settings` wraps `workflow._prepare_dag`, because Snakemake sets groups and the batch after loading the Snakefile. `--batch` names a single rule, so it is redirected to the active version, as `-R` already is.
- This edits `ResourceSettings._parsed_overwrite_threads` and `_parsed_overwrite_resources` and wraps `_prepare_dag`. All three are private to Snakemake, so check them when moving the 9.27 pin.
- `--cache RULE` still matches only the exact rule name.
