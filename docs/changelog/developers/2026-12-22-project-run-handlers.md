# Project handlers run next to the run recorder

- Snakemake keeps one `onstart`, `onsuccess` and `onerror`. `RunRecorder.register` used to replace the project's in `SM.finalize()`, and a handler defined after that call replaced the recorder's and disabled run records. `register` now joins the two, and runs after the whole Snakefile is loaded, so the position no longer matters.
- Order: the project's `onstart`, then the record; the record, then the project's `onsuccess` or `onerror`.
- `Context._after_loading` wraps `workflow._prepare_dag` once for this and for `_pass_on_dag_settings`. `register` also uses the private `workflow._onstart`, `_onsuccess` and `_onerror`.
- The `--no-hooks` warning was never printed, because Snakemake sets that option after loading the Snakefile. It is now printed once per real run.
