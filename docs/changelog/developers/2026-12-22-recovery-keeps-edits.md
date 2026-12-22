# Recovery keeps files edited after a crash

- `txn.rollback` replaced the files of a partly written operation with their backups, even if the user had edited them since. The plan now stores the SHA-256 of every planned write (`written`). A file with neither its old nor its new content stops the rollback before anything changes. A missing file does not.
- `txn.interrupted_operations` says whether `snakemolt restore` will finish or undo the operation.
- `txn.finish` drops a staged working directory whose analysis no longer has a definition.
- An unreadable `plan.json` gives an error that names the journal instead of a traceback. `tree` still works.
- `lifecycle.restore` picks its analyses after recovery. Before, it created `results/<name>` for a derivation it had just undone, and skipped recovery if no analysis was left.
