# Redefined Python names stop a promotion

- `scan.defined_names` returns the global names a rule file binds, with their definitions. It compiles the file with `snakemake.parser.parse` and reads the result with `ast` and `symtable`. It does not see `import *` or names set through `globals()`.
- `overrides.redefined_names` compares an analysis's own rule file with the shared files and its ancestors' files. Modules are left out: each has its own namespace.
- `promote.make_plan` blocks on such names in the child, and on new ones that the promotion would cause in another live analysis. `--accept-conflicts` does not lift the block.
- `checks.check_redefined_names` reports them as warnings for live analyses.
- `Project.shared_rule_files` holds the file listing that was inside `scripts.shared_rules_catalog`. The unused `analysis_names` parameters are gone.
