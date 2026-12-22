# Selective promotion moves settings only

`snakemolt promote C --config /stats/top_n` works as before, including `--to`. The options `--rule` and `--script` are removed, because moving a single rule could leave behind something it needed and break both analyses. Use full promotion to move rules and scripts together with the settings, or [move one by hand](../../tutorial/06-promote.md#move-one-rule-or-script).

Full promotion now also handles a setting that the child had already sent up. If you change it again in the child, the new value moves to the parent. Before, Snakemolt could keep the old value and say that the parent had changed it.
