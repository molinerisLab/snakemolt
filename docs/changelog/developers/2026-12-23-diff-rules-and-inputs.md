# Origins of an output in `diff`

- New `origins.py`. `collect` walks from an output to its raw inputs through `.snakemake/metadata`, using the fields `rule`, `code`, `input`, `input_checksums` and `starttime`. `compare` turns two walks into differences and notes. Run records are unchanged.
- `code` is the rule's text before wildcards and parameters are filled in, the same field that Snakemake uses for "code has changed", so a different setting does not count as different code. Private versions of a rule are compared under the name of the shared rule.
- The walk stops at an intermediate file that is newer than the output made from it, because its metadata describes a later job. Nothing is then called missing on that side.
- An input without a recorded checksum counts as unchanged if its modification time is before the start of every job that read it.
- `diff --recorded` compares the commits of the two runs with `git diff`, without private rules and scripts, and only prints a hint.
- `reuse.relative_workdir_path` is now public.
