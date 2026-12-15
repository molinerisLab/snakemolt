# Instructions for coding assistants

Documentation lives in `#:` comments next to the code; `docs/reference/` is generated from them.

- Above each rule: a `#:` block with `@summary:` (one line, required) and optional `@tags:`,
  then method, assumptions and limitations where useful.
- Above each named input or output: what the data are and their format; for tables, a line
  `Columns: a, b, c`. Never repeat the path or the name the rule already states.
- At the top of each Snakefile or .smk file: a block with `@module:` describing the file.
- Never evaluate an input function to find its files; describe what it selects.
- Never edit files under `docs/reference/`; run `snakemolt docs build`.
- Every scientific description you write is a draft: an analyst who knows the method reviews it.
- Never edit `config/lineage/` or `workflow/analysis_scripts/<analysis>/manifest.yaml`; both are written by snakemolt.
- To modify a rule's script for one analysis only, run `snakemolt override <analysis> <rule> --script` instead of editing shared scripts under `workflow/`.
