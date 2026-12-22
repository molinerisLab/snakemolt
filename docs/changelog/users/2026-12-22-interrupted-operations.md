# Interrupted commands no longer undo later work

If a command such as `derive` was killed just before it finished, a later Snakemolt command could remove the new analysis and its results. Snakemolt now completes such a command instead. `run`, `check` and `tree` tell you when a command was interrupted. Use `snakemolt restore` to recover, then continue.
