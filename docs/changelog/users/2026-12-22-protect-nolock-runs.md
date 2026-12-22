# Analyses running with `--nolock` are protected

`delete`, `freeze`, `promote`, `override` and `derive` with result reuse now also refuse while an analysis is running with `--nolock`. Before, `delete --workdir` could remove its results during the run.

This works on the computer where the run was started, and not together with `--no-hooks`.
