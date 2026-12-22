# Git submodules are refused

- `gitutil.refuse_submodules` stops on any index entry of mode 160000 in the repository that contains the project. `layer.setup`, `Transaction.require_repo` and `derive --worktree` call it; `check` reports it as an error. Read-only commands such as `tree`, `diff` and `trace` still work, and so does `restore`.
- Removed: `gitutil.submodules`, `owning_repo` and their helpers, the per-submodule patches (`<run>.module-<i>.patch`) and the `git.modules` field of run records. `schema_version` stays 1. `trace` and `diff` no longer read that field from older records.
- A path inside any nested Git repository now counts as uncommitted.
- `lineage` still recognises submodules in old commits: evidence from such a commit is reported as not verifiable.
- The generated CI file no longer checks out submodules.
