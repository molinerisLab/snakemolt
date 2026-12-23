> **Updates after approval (2026-12-11)**
> - Repo location: `SnakeMolt/Snakemolt/` (not `SnakeMolt/` itself). Paper files and `snake-rna-seq/` stay outside the repo.
> - Item 2 decided by Phase 0: **entry point (b)**, a `workflow -> ../../workflow` link in each working directory. See `phase0.md`.
> - Snakemake pinned to **9.27.2** (has `--conda-prefix`; the `--software-deployment-prefix` rename is only on Snakemake's main branch).
> - Shared env prefix: `../../.snakemolt/envs` in the workflow profile (Phase 0: relative prefixes resolve against the working directory).
>
> **Implementation choices (2026-12-14)**
> - Override versions resolve relative paths (`script:`, `conda:`, `notebook:`) like the rule they extend, so overriding a module rule keeps the module's files; own files use `SM.path(...)`.
> - `promote` compares per key, three ways, against the derivation baseline: parent unchanged → the child's value moves; child's value equals the baseline → nothing moves (the parent's later change stays); both changed differently → conflict.
> - `promote --accept-conflicts` covers both kinds of conflict: it takes the child's value for conflicting keys, and goes ahead although other live analyses will stop on competing overrides (they are listed).
> - `promote` refuses when there is nothing to move and points to `freeze`. The child's rule file moves to the end of the parent's, with the child's rule names renamed to the parent's suffix.
> - Docs: rules listed under `[docs] no_summary` in `snakemolt.toml` (default `["all"]`) need no `@summary`; overrides without a summary, or still with the stub's TODO, only warn. Config lookups and input functions are shown as unresolved without a warning; positional, multi-line, `expand()` and `unpack()` entries warn, as the design says.
> - `init` builds `docs/reference/`, so a new project passes `docs check`; lifecycle commands that change a rule file print a note when the reference becomes stale (they don't rebuild it).
> - Run records: a run's start is measured on the filesystem's clock (the mtime of a probe file in `.snakemake/`), because Snakemake's `starttime` is a marker file's mtime. Writers are the jobs whose marker is at or after that time, with no tolerance; a 2 s tolerance had attributed the parent's copied results, or the previous run's last jobs, to the next run (found by CI on Linux).
> - Review fixes (2026-12-14). Reuse copies Snakemake metadata, never hard-links it (Snakemake rewrites records in place). Reuse transfers only outputs with a current metadata record, meaning complete, current format, and the file's mtime still equal to the record's `endtime` (a `--drop-metadata` run rewrites the file but leaves the old record) (plus files inside a recorded `directory()` and the logs a record lists); everything else stays behind and the child's run rebuilds it if it is an output, because Snakemake keeps an output without a record even when its params change. A run's record claims only outputs of jobs in its own DAG, so concurrent runs with disjoint outputs, or a `--no-hooks` run alongside, are not claimed; there is no per-analysis lock (a lock taken when the Snakefile loads also blocked dry-runs, and Snakemake decides only later whether jobs run). Snakemolt does not patch Snakemake's params check: Snakemake compares the set of param values, so swapping two params' values does not rerun a job, which the project guide documents; a fingerprint of all values made jobs with unserializable params rerun on every invocation. Trace and diff require the recorded metadata fingerprint and output stamp to match; promote renames rule names only at identifier positions; run records keep a separate patch per dirty submodule; analysis names must match the file name exactly (case-insensitive filesystems); the wheel includes `.github/`.
> - Second review fixes (2026-12-14, `review-e07e775.md` findings 1–4). An override replaces the shared rule: `finalize()` removes every replaced version from Snakemake's rule registry, rebinds `ruleorder`/`localrules` entries to the newest version and drops inputs pinned to a replaced rule (`rules.R.output`), so Snakemake can neither fall back to the shared rule when an input of the override is missing nor bind the shared producer. Reuse needs positive evidence per output: besides a current Snakemake record, the latest run-record claim must be a real write (`recorded`) with the same metadata fingerprint and output stamp, so outputs of `--no-hooks` runs (including an unrecorded `--touch`) stay behind; and every output made, directly or transitively through recorded inputs, from a file that stays behind stays behind too (Snakemake reruns a job only from its own record, so a reused merge hid rebuilt counts). A deleted `temp()` output whose record still matches does not count as staying behind. Writers attributed when closing a killed run are `unconfirmed`: a run with `--no-hooks` in the same window leaves the same traces, so trace, diff and reuse do not take them as evidence.
> - Second review fixes, continued (findings 5, 7, 9, 10). A rule file's `#: @module:` block ends at the first blank or non-comment line, as in the docs generator, so a rule right below it moves with promote and stays after the copied versions in freeze; promote also blocks if a renamed rule would not appear in the parent's simulated rule file. Clean checks include every rule file of the chain, existing or not, so an uncommitted deletion of one blocks derive, freeze, promote and override. `delete` also requires every file it removes to be in `HEAD`: a file Git ignores is never in `git status`, so being clean did not mean recoverable. Lifecycle commands refuse to create a file that Git ignores (`.gitignore`, `.git/info/exclude`, `core.excludesFile`). `diff` compares the rules each analysis adds (live and recorded: run records gain `added_rules`, fingerprints of their text; older records are labelled as not comparing them), and output comparisons show the producing rule when it differs.
> - Review of 8cae2ec. When `#: @module:` runs straight into a rule, its tagged lines (`@summary`, `@supersedes`) stay with the rule, so promote and freeze no longer drop a `@supersedes`; freeze refuses to write a rule file that would not load, and promote blocks override problems it would add to the parent. Statement texts (fingerprints, copies) end where Python's tokenizer finds the next top-level token, so a multi-line string with lines at column 0 stays inside its rule. `delete` compares each file's content with `HEAD` (`git hash-object`), since `git status` hides files marked assume-unchanged or skip-worktree, and Git paths are taken without following a link in the last component, so an untracked link to a committed file is not mistaken for it. Clean checks count ignored files the command reads as uncommitted, and `snakemolt check` reports analysis files Git ignores as errors. A run that reads an analysis file Git ignores (configuration, defaults, `snakemolt.toml`, rule files) is recorded as dirty, lists it under `git.ignored_inputs` and carries its content in the run's patch. Ignore checks ask Git which paths are ignored before asking why, so a `!` exception is not taken for an ignore rule. Added rules are compared only when both run records have their fingerprints.
> - Review of 00600a2, findings A and B. Run-record writers name their Snakemake job (`job`, from the metadata record's `job_hash`, shared by all outputs of one job). Snakemake checks a job's params, code and input only when every output has a record, so reuse leaves all outputs of a job behind when one of them lacks usable evidence; writers of older records, which lack `job`, are grouped by rule within their run record, which can only leave more behind. An input pinned to a replaced rule (`rules.R.output`) is pinned to the newest version instead of being unpinned: unpinned, Snakemake could pick a competing producer by ruleorder or take a stale file at the old path. When the override moved the output, the input follows it by output name, else by position if both rules have as many outputs; otherwise the workflow refuses to load.
> - Review fixes (2026-12-15, post-`b4584db`). `_rebind_proxies` now also rebinds `rules.R` and `checkpoints.R` (including intermediate overridden checkpoint names) to the newest override for lookups evaluated at runtime (input functions, `lambda wc:` param functions, `run:` code). Direct output references in static `params:` follow overrides too. A path already converted to ordinary text has lost its producer identity. File dependencies belong in `input:`. Configuration requires string mapping keys and JSON-compatible values. Quote ISO dates to preserve them as text. Diff and promotion distinguish booleans, integers and floats. Clean checks compare requested files against a temporary HEAD index to detect edits hidden by cached file metadata while respecting Git filters. `FINGERPRINT_VERSION` stays `2` because version `2` was introduced on this branch and had not been committed or released prior to the `overrides.py` tokenizer fixes. Top-level `minProperties`, `maxProperties`, and `propertyNames` are rejected during schema composition because the merged root combines every module schema plus `snakemolt` (they remain valid inside nested `properties`).

# Snakemolt template v1: review decisions and build plan

## Context

**Goal (your answer to item 1):** build the *full* v1 template first, then use it to generate the tutorial for thesis students.

This file amends the existing design in `~/.opencode/plan/snakemolt-template.md`. That design stays the base: everything in its §0 still holds. Item numbers below match the review's §3.

**Starting state:** the code goes in `/Users/aleone/Documents/prj/SnakeMolt/`, as a new Git repository; see §5. That folder holds the paper files, `.opencode/` and `snake-rna-seq/` (a separate Git repository).

**Snakemake source facts this plan relies on.** These were checked in the `snakemake-audit` checkout, `v9.27.0-48`:
- A symlinked Snakefile is made absolute but not resolved, and `include:` paths resolve against that unresolved path.
- The workflow profile is searched in `./default`, `./profiles/default` and `<snakefile parent>/profiles/default`.
- `--config` and `--configfile` values are merged and re-applied after every `configfile:`.
- `validate()` sets schema defaults unless told not to (`set_default=True`).
- An `onstart:` in an included file counts as main and can replace the handler. Only modules are excluded.
- `onstart` runs for `--touch` runs.
- `workflow.ruleorder()` is a plain Python method.
- Metadata records contain `starttime`, `endtime` and `incomplete`, and are keyed by output path.
- **New finding:** this checkout has `--software-deployment-prefix` (alias `--sdm-prefix`, accepts `~` and `$VARS`) instead of `--conda-prefix`. Command-line flags change between versions, which is why item 11 pins Snakemake exactly.

---

## 1. Decisions

| # | Decision |
|---|---|
| 1 | Build the full v1 (all the commands in the design's §5, plus `init` and `check`). The tutorial comes after, built on the Phase 0 fixture and the template. |
| 2 | Phase 0 tests both entry points. (a) is the plan's: `Snakefile` link, `profiles` link, and the layer anchors paths. (b) is a single `workflow -> ../../workflow` link. **Rule: choose (b) if it passes every Phase 0 entry-point test, otherwise (a).** Either way, the layer gets the project root from `Path(workflow.main_snakefile).resolve()`. |
| 3 | Provenance design: see §2. |
| 4 | Transactions using a lock, a journal and backups: see §3. |
| 5 | `derive`, `freeze`, `promote` and `delete` require clean Git status for every file they **read or write** (the parent chain's configs and override files). |
| 6 | `freeze`, `promote`, `delete` and `override` refuse while an affected analysis holds a Snakemake lock (a non-empty `.snakemake/locks/`). For `promote`, that's the parent and its live descendants. The error message tells the user about `snakemake --unlock`. |
| 7 | A rule's owner is the file it lives in, and its base is the `X` in `use rule X as Y`; suffixes are never parsed. Name checks are scoped to one chain. Analysis rule files may add new rules named `<rule>_<A>`. An analysis requests extra targets through the reserved key `snakemolt: {targets: [...]}`. It inherits along the chain like any other key; as a list, it's replaced whole when overridden. |
| 8 | The promote preview lists the live descendants whose configuration or overrides change, **and** the ones that would hit an override conflict, such as a sibling overriding `R` directly once the parent gains `R_P`. |
| 9–14 | My choices: see §4. |

**Amendment to item 5 (confirmed 2026-12-14):** `override A R` checks only the files it reads, not the one it writes.
- The ancestors' override files must be committed: the stub extends the newest version found there, and an uncommitted version could disappear.
- `workflow/rules/A.smk` may hold uncommitted edits: `override` records no baseline, and refusing would block adding two stubs in a row.
- It still goes through the journal, so a failure restores `A.smk` exactly, uncommitted edits included.

---

## 2. Provenance design (item 3)

**Where records go.** Each run writes `.runs/<UTC-timestamp>_<id6>.yaml`. If the tree is dirty, the run also writes `<same>.patch`.

**Handlers.**
- Snakemake keeps one `onstart`, `onsuccess` and `onerror`. Once the whole Snakefile is loaded, Snakemolt replaces each with one that calls the project's handler and its own. The project's `onstart` goes first, so a run that it stops has no record. At the end the record goes first, so a failing handler cannot leave it open. (Until 2026-12-22 the two silently replaced each other.)
- The static scanner refuses `onstart:`, `onsuccess:` and `onerror:` in an analysis's rule file, `workflow/rules/<analysis>.smk`. Shared rule files can define them. The run stops at load and names the file.

**Which outputs a run wrote.**
- **Main source: Snakemake's metadata.** At the end of the run, list the `.snakemake/metadata/` records whose file mtime is at or after the run start. Decode each output path and read the record.
  - `starttime` ≥ run start and not `incomplete` → writer state **recorded** for this run.
  - Marked `incomplete` → writer state **incomplete**.
- **Fallback: the log file.** It's used only to close records left open by killed runs (see below), and only for jobs that are also confirmed by metadata.

**Runs that can't be attributed reliably.**
- `--touch` (`workflow.touch`): the record says `mode: touch`, and touched outputs get writer state **unknown**.
- `--nolock`: there is no lock to find, so a record with `nolock: true`, outcome `running` and a live process on this host stands in for it (2026-12-22). The record says `nolock: true`, and its attributions are flagged as unreliable, because another run could have written in the same time window.

**Killed runs.** The next `onstart` finds a record with outcome `running` and checks that its run is gone: the record's process id no longer exists on this host, or, for a record written on another machine (or without a process id), no Snakemake lock other than the current run's is held. It then closes the record as `interrupted`, listing as writers the outputs that run had planned and that metadata shows written in its time window, with state **unconfirmed**: a run with `--no-hooks` in that window leaves the same traces, so trace, diff and reuse do not count these writers as evidence.

**Input manifest.** RNA-seq-specific fields don't belong in the core record. The project Snakefile passes a hook instead: `snakemolt.setup(workflow, config, input_manifest=fn)`. `fn(config)` returns a dict, which the RNA-seq layer fills with samples, FASTQ size and mtime, and the metadata-table checksum. The core stores the dict without interpreting it.

**Patch.**
- Contents: `git diff HEAD` plus untracked files that Git doesn't ignore (`git ls-files --others --exclude-standard`).
- Cap: 5 MB in total. Above the cap, record each file's path and sha256 and set `patch_truncated: true`.

**Record fields.** Those in the design's §7, plus:
- `mode` and `nolock`;
- `writer_evidence: metadata|log`;
- the `input_manifest` dict;
- the Snakemake and Snakemolt versions;
- the software-deployment prefix.

---

## 3. Transactions for lifecycle commands (item 4)

Every lifecycle command runs inside `snakemolt.txn` and follows these steps:

1. **Lock.** Take a `fcntl.flock` on `.snakemolt/lock`. The lock is released automatically if the process dies. `.snakemolt/` is ignored by Git.
2. **Recover.** If `.snakemolt/journal/` exists, first recover the interrupted operation, then continue. If all its tracked files were written (state `moving`), finish it: the user may have committed or run the result since. Otherwise roll it back, unless one of its files has neither its old nor its new content: the user edited it since, so stop, name the file and change nothing. An interrupted `delete --workdir` always rolls back until it is done, which keeps the results. `run`, `check` and `tree` report an interrupted operation without changing it.
3. **Preconditions.** Name valid, Git clean (item 5), no Snakemake locks (item 6). Nothing has been written yet.
4. **Prepare.** Compute every new file's content in memory. Write `journal/<id>/plan.json`, listing the paths to create, modify and delete and the working directory to stage. Copy every file to be modified into `journal/<id>/backup/`.
5. **Stage.** Build any new working directory in `results/.snakemolt-stage-<id>/`. `delete` instead moves the old directory to `results/.snakemolt-trash-<id>/`.
6. **Apply.** For each tracked file, write `path.tmp` and then `os.replace` it. Mark `plan.json` as `moving` (not for `delete --workdir`), then rename the staged directory into place.
7. **Commit.** Mark `plan.json` as done, remove the journal and the trash, and print the suggested Git commit.

**Rollback**, whether after an exception or during recovery at step 2:
- restore the backups;
- delete the files that were created;
- remove the stage directory, or move the trash directory back.

**Testing.** The environment variable `SNAKEMOLT_FAULT_AT=<step>` aborts at a chosen step. Integration tests use it to check that every step rolls back exactly.

---

## 4. Choices for items 9–14

**9. Freeze vs. later schema changes.** Keep strict validation and add diagnostics, with no automatic migration (as agreed).
- **Schema:** every key is `required`, and `additionalProperties: false` at every object level below the top.
- **CI:** validates `config/defaults.yaml` on its own against the full schema.
- **`snakemolt check`:**
  - resolves and validates every analysis, live or frozen;
  - runs the static scanner on the override files;
  - checks that each `parent:` agrees with `config/lineage/`, and checks naming.

  It runs in CI and is offered as an optional pre-commit hook.
- **On failure, it prints each problem as a JSON path:**
  - `missing /DGE/new_key (defaults.yaml: 0.05)`
  - `unknown /DGE/old_key`

  The analyst then fixes the frozen snapshot by hand.

**10. Config passed to modules.** `config: config`: every module receives the whole config.
- Why: official-layout and catalog modules expect their keys at the top level, and shared keys (samples, reference) are then written once.
- Snakemolt builds the project schema at load time by **merging the modules' top-level `properties`**, with top-level `additionalProperties: false`. Combining schemas with `allOf` would not work here, because `additionalProperties` ignores properties declared in the `allOf` parts.
- Two modules defining the same top-level key differently is an error.
- **Rule for modules in the template:** any internal `validate()` call uses `set_default=False`, and the module's schema allows other top-level keys.
- Phase 0 checks whether a module receives a copy of the dict or the same object.

**11. Pinned environment.**
- `init` writes `environment.yaml`, pinning python, git, `snakemake==<exact>` and `snakemolt==<exact>` (installed from a Git tag via pip until it's on bioconda).
- `init` also writes `snakemolt.toml`, which holds both pins and the project settings, including the env prefix.
- At load, `setup()` compares the installed versions with `snakemolt.toml` and stops on any mismatch. `check` verifies that the two files agree.
- Shared env prefix: `.snakemolt/envs/` in the project. The profile gives it as a path relative to the working directory, `../../.snakemolt/envs`, provided Phase 0 confirms Snakemake resolves it after changing into the working directory. Otherwise it's `~/.snakemolt/envs/<project-id>`. Users can override it with an environment variable for clusters with small home quotas.

**12. Missing pieces.**
- **`snakemolt init`**, rather than copier. The skeleton ships inside the package, so the skeleton's version is the package's version; this follows the agreed "one pinned package" decision. A `snakemolt upgrade` command is deferred; v1 documents the manual upgrade.
- **Tests (pytest):**
  - `tests/unit/`: merge, resolve with value origins, naming, scanner, conflict detection, lineage input/output.
  - `tests/integration/`: real Snakemake runs on copies of `tests/fixtures/threerule/`, using both ways of starting a run and covering every lifecycle command and fault injection.
  - `tests/fs/`: reflink tests on a macOS runner (APFS) and on a Linux runner with an XFS loopback image created with `mkfs.xfs -m reflink=1`.
- **Build order:** overrides become an explicit step before freeze; `init` and `check` are added; `delete` is placed (see §6).

**13. Reflinks.**
- **Implementation, in pure Python:** `ioctl(FICLONE)` on Linux (Btrfs, XFS with reflink, OpenZFS ≥ 2.2) and `clonefile()` via `ctypes` on macOS (APFS). Avoiding `cp` avoids the differences between GNU and BSD versions.
- **Before starting, clone one probe file** from the parent into the stage directory. If that fails, nothing is created, and the error gives the estimated full-copy size and the `--copy` and `--hardlink` options.
- **Timestamps:** copy file mtimes, and set link mtimes with `os.utime(..., follow_symlinks=False)`.
- `derive --reuse-results --dry-run` reports which methods work on this filesystem and how big a copy would be.
- **Tutorial:** reuse is explained as depending on the filesystem. The lab server's filesystem is still an open question; it doesn't block anything.

**14. Paper.** Leave it alone until after the tutorial. Keep `docs/design/paper-deltas.md` in the template repo, starting with:
- the baseline location (`config/lineage/`);
- Figure 1 links, depending on the item 2 choice;
- the input manifest moving out of the core record;
- the flag renamed from `--conda-prefix` to `--software-deployment-prefix`.

---

## 5. Repository and skeleton

**The code repo** is `/Users/aleone/Documents/prj/SnakeMolt/`, a new Git repository on `main`. The empty `snakemake-project-template/` folder is no longer used.

**Bootstrap:**
- Run `git init -b main` in `SnakeMolt/`. No remote is added and nothing is pushed.
- Existing files stay where they are; nothing is moved:
  - The paper files `Snakemake paper.{md,Rmd,pdf}` and `snakemolt-manuscript-assets/` are tracked as they are. The Rmd refers to the assets by relative path, so moving them would break it.
  - `snake-rna-seq/` is a separate Git repository with its own history. Add it to `.gitignore`; step 12 ports from it later.
  - `.opencode/` holds the other tool's notes. Add it to `.gitignore`, along with `.DS_Store`, `.snakemolt/`, `results/` for fixtures and tests, `__pycache__/`, `.venv/` and `*.egg-info/`.
- Copy `~/.opencode/plan/snakemolt-template.md` into `docs/design/design.md` and this plan into `docs/design/decisions.md`, so the design lives with the code.
- Commits: I'll suggest one at the end of each build step and commit only with your OK, starting with the bootstrap commit.

```text
pyproject.toml                 # package "snakemolt"; console script "snakemolt"
src/snakemolt/
  resolve.py   schema.py   lineage.py   naming.py
  scan.py          # static reader: use-rule lines, #: blocks, forbidden handlers (shared by overrides + docs)
  overrides.py     # chain inclusion list, ruleorder, conflict detection, freeze copy
  layer.py         # setup(workflow, config, input_manifest=None)
  runs.py          # run records, writer evidence, closing interrupted runs
  txn.py           # lock, journal, backups, rollback, fault injection
  reuse.py         # FICLONE/clonefile, copy, hardlink, metadata copy, link rebasing, mtimes
  commands/        # init new derive freeze promote delete override run show_config diff tree trace check docs
  docs/            # generator (#: grammar, pages, indexes, coverage)
  skeleton/        # files written by `init`
tests/unit  tests/integration  tests/fs  tests/fixtures/threerule/
docs/design/     # design.md (merged plan), phase0.md (results), paper-deltas.md
.github/workflows/  # unit + integration (Linux), fs (macOS + XFS loopback), check/docs
```

**What `init` writes:** the layout from the design's §2, plus:
- `snakemolt.toml` and `environment.yaml`;
- `.snakemolt/` in `.gitignore`;
- `workflow/Snakefile`, calling `snakemolt.setup()` at the end;
- the Snakemolt section of `config/defaults.yaml`;
- `AGENTS.md` and the docs/CI scaffolding.

**File formats** (the design's §13 left them open):
- **`config/lineage/<A>.yaml`:**
  - `schema_version`, `analysis`;
  - `derived`: `parent`, `date`, `project_commit`, `snakemolt_version`, `baseline.config` (the parent's full effective config) and `baseline.overrides` (path → Git blob id for each override file in the chain, recoverable with `git cat-file` because item 5 guarantees they were clean);
  - `events`: a list of `{type: freeze|promote|promoted_into, date, commit, keys, rules}`.
- **Run record:** the fields in §2.

---

## 6. Build order

1. **Phase 0** (`tests/fixtures/threerule/`, results go in `docs/design/phase0.md`). Settle every item marked UNVERIFIED in the design's §11, plus:
   - entry point (a) vs. (b), each started both ways (plain `snakemake` inside `results/A`, and `--snakefile`/`--directory` from the root). For each: are includes, `conda:`, `script:` and module paths found; is the profile found; is the conda env hash the same; is a `..` above `workflow/` handled correctly;
   - is a relative env prefix in the profile resolved after changing into the working directory;
   - does `include:` work inside a Python loop;
   - does `workflow.ruleorder` work when called from the package;
   - what does the ambiguity error say;
   - do `--touch` and `--nolock` trigger the hooks;
   - can a handler in an included file replace Snakemolt's;
   - does a module receive a copy of the config dict or the same object;
   - can metadata mtime and `starttime` attribute writers, including for a killed run;
   - is copied metadata honoured in a new working directory.
2. Repo bootstrap in `SnakeMolt/` (§5); package skeleton; `resolve`, `schema` and `naming` with unit tests.
3. `layer.setup()`: version checks, resolution, CLI overrides applied last (refusing `--replace-workflow-config`), validation, preflight hook, targets from `snakemolt.targets`.
4. `init`, `new`, plain `derive` (with `txn` and the lineage file), `run`, `show-config`, `tree`.
5. Run records (§2).
6. Overrides: chain inclusion, ruleorder, scanner, conflict detection, the `override` command.
7. `freeze` and `check`.
8. `derive --reuse-results`: reflink first, then `--copy` and `--hardlink`; filesystem tests.
9. `promote`, with the full preview (item 8).
10. `delete`, `diff`, `trace`.
11. Docs generator and `docs build` / `docs check` with CI. This is independent of steps 3–10, so it can be pulled earlier.
12. Port the RNA-seq application layer: input manifest, preflight, interface files, SnakeReferences. **Deferred (2026-12-14):** left out for now; the core keeps the `input_manifest` and `preflight` hooks it needs.
13. *(Then)* Generate the tutorial from the fixture and the template.

---

## 7. Verification

- **Phase 0:** every item in the design's §11 and §6.1 above is marked confirmed or refuted, with the command used and its output, in `phase0.md`.
- **Each step:** `pytest tests/unit tests/integration` passes. From step 8, `tests/fs` passes on macOS, and on Linux with XFS loopback.
- **End to end on the fixture:**
  1. `init`, then `new airway`, then run.
  2. `derive airway airway_x --reuse-results`, change a parameter, run. Only the affected jobs rerun.
  3. `freeze`, then `promote` on a second child, then `check`.
  4. Run records are identical between plain `snakemake` in `results/A` and `snakemolt run A`, apart from how the run was started.
  5. Fault injection at every `txn` step leaves the project unchanged.
- **Done:** `snakemolt check` and `docs check` pass in CI on the skeleton generated by `init`.

## 8. Still open (doesn't block anything)
- The lab server's filesystem (decides whether reuse works there or needs `--copy`).
- When to port the RNA-seq application layer from `snake-rna-seq` (step 12, deferred).

## 9. Worktrees and result reuse (2026-12-15)

For manually managed checkouts, Git owns worktree creation, branch management, merging and removal. Snakemolt reads Git's primary checkout to share the default Conda cache after successful lifecycle commands and to suggest a source when local results are missing. It never links user data automatically, except in [workspaces](#workspaces-2026-12-22).

Manual cross-checkout transfers require an explicit `--from DIR` and a transfer mode on `derive` or `restore`. Definitions and tracked lineage stay local. The producing run's records travel with the outputs. A different checkout may have older, different data under identical paths, so reuse verifies external inputs against recorded checksums and omits unverifiable jobs and their dependents. See [hybrid worktrees](hybrid-worktree.md).


## Managed variants (2026-12-17)

Replaced by [workspaces](#workspaces-2026-12-22).

Explicit `derive --worktree` creates a branch and a sibling checkout from a clean source revision. The primary checkout owns persistent results. Each branch retains its own local inheritance tree. No cross-branch synchronization happens during a run. Reuse applies cross-checkout validation even when the checkout paths share a physical results root. See the [implementation plan](worktree-variants-plan.md).

## Selective promotion moves settings only (2026-12-22)

`promote --rule` and `--script` are removed. Moving part of a rule file needs every name the rule uses, and Python gives no reliable static answer: a rule using a constant from `LOW, HIGH = 2, 4` was moved without it, was reported as free of conflicts, and broke both analyses. A setting has no such dependencies, so `promote --config` stays, with `--to`. Rules and private scripts move with full promotion, which transfers the whole rule file, or by hand.

Moving the whole file avoids missing names, not colliding ones. All rule files are included into one namespace, so with `MIN = 2` in the parent and `MIN = 9` in the child, a parent rule that reads `MIN` in a `lambda` already uses 9 in the child, and would in the parent after a promotion. Promotion therefore stops if the child's file defines a Python name differently than a file included before it, or if another live analysis would do so to the promoted rules. `check` warns about it in the child. Snakemake's own parser (`snakemake.parser.parse`) finds the names. Equal definitions, such as the same import, are fine.

Full promotion compares each setting with the value the child last promoted selectively, if any, instead of the one at derivation. Otherwise the child's own transfer looks like a change made by the parent.

## No Git submodules (2026-12-22)

A module is an ordinary folder tracked by the project. Commands that record commits, every run and `check` refuse a repository that contains a submodule, anywhere in it: a commit of the project holds only the submodule's commit id, not the files that the run used. Supporting them needed a patch per submodule, a search for the repository that owns each file, and a second set of rules for uncommitted changes. `git add` also turns a folder obtained with `git clone` into a submodule without its files, and `git status` then looks clean. Reading old commits still recognises submodules, so that a missing file is not taken for a deleted one.

## Workspaces (2026-12-22)

`derive --worktree` gave a variant its own code but kept its results in the main project and read the main project's inputs. One working directory then served two definitions: a tracked input changed on the branch was ignored, the analysis stopped working after its branch was merged, and removing the checkout orphaned the results. `snakemolt workspace` replaces it.

- A workspace is a locked Git worktree in `worktrees/<name>/`, on the branch `workspace/<name>`. It is an ordinary, self-contained project with its own tracked inputs and its own `results/`, so commands need no special case for it. Being inside the project folder, it is on the same filesystem, where copy on write and renames work.
- `workspace add` gives unchanged files the times they have in the main project, and links the inputs that Git ignores with the time of their targets. Otherwise Snakemake reruns finished steps. The marker `.snakemolt/workspace.json` is written last: a workspace without it is unfinished.
- `workspace keep` moves results by renames instead of copying them, because a rename brings every file, needs no space and is complete or not done at all. The code comes first, with a fast-forward merge, so a conflict can only happen in the workspace. Results that cannot be renamed, because a results folder is a link or on another disk, are copied by the user with the commands that `keep` prints after the merge. Results whose last run did not succeed never replace others. A working directory that holds the only copy of results is never registered as a stage of a `Transaction`, whose rollback deletes its stages.
- After the merge, only the scripts of the kept analyses get the time of their last edit. Snakemolt compares the contents of scripts, so other analyses still notice the change. Any other file keeps the time of the merge, even under `workflow/`: with an older one, an analysis made from the previous version of an input would count as up to date. The price is that a changed tracked input above 1 MB makes its rules run again for the kept results too.
- `workspace remove` refuses to delete results or ignored files that the main project lacks. A file counts as the workspace's own if it is missing in the main project, or differs there and was changed after the workspace was created. A difference alone is not enough, because every older copy differs after a rerun in the main project.
- `save` and `workspace keep` are the exceptions to "Snakemolt never commits". They let a user who does not know Git finish the work, and they show the Git commands they run. Git's messages are translated, so the code uses only exit codes and machine-readable output.
- An input without a recorded checksum (Snakemake records none above 1 MB) is accepted for reuse if it is the same file or has the same content as the source's input, and that one is not newer than the output. Requiring a checksum meant that nothing was reused with real data.
- Bringing later commits of the main project into a workspace is left to `git merge`.
