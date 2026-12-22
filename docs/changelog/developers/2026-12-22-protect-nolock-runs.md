# Runs with `--nolock` are protected

`txn.running_analyses` looked only for lock files, so commands could change or delete an analysis during a `--nolock` run. `txn.require_no_run` replaces it for both callers (`Transaction.require_not_running` and `reuse.require_source`) and also asks `runs.live_run_without_lock`: a record with `nolock: true`, outcome `running` and a live process on this host. `runs.process_alive` is shared with `RunRecorder._still_running`.

Not detected: a `--nolock` run on another host, one that also uses `--no-hooks`, and the time before `onstart`. A killed run whose process id was taken over by another process still looks alive; the error names the record to delete.
