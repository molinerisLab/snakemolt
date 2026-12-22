# Your own `onstart`, `onsuccess` and `onerror` now work

If a project defined one of these in its Snakefile, either it never ran or Snakemolt stopped recording runs, without a warning. Now both work, wherever you define it. See [Act when a run starts or ends](../../tutorial/10-workflow-helpers.md#act-when-a-run-starts-or-ends).

If your Snakefile already contains such a handler that never ran, it will run from now on.

Snakemolt also warns again that a run with `--no-hooks` is not recorded.
