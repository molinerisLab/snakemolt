# Snakemake settings for a rule now apply to its overrides

Threads, memory and other resources set for a rule in a Snakemake profile, or with `--set-threads`, `--set-resources` and `--groups`, were silently ignored in analyses that override that rule. So were `--batch` and `--consider-ancient`. They now apply to the override too. To give one analysis different values, add an entry with the name of its override, such as `count_words_c`.

If your profile already sets values for a rule you override, the next run of that analysis will use them.
