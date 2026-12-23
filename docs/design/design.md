# Snakemolt project template — design plan

Status: design only. No code, paper text, or evaluation in this phase.
Sources: `Snakemake paper.md` / `Snakemake paper.pdf` (current; the Google Doc is deprecated), `Snakemake paper.Rmd`, and the author decisions recorded below.
Version 1 assumes projects already follow the new layout; there is no migration of existing analyses. No runtime target (OS, filesystem, cluster) is fixed yet.

Legend: **Agreed** = author decision or paper content. **Proposed** = design choice made to fill a gap; treat as accepted unless revised.

---

## 0. Fixed decisions (Agreed)

| Area | Decision |
|---|---|
| Checkout model | One project checkout; each analysis has its own working directory. Snakemolt does not create or manage Git worktrees. |
| Verb | `snakemolt derive PARENT CHILD`. "Clone" appears only in the paper, for the filesystem mechanism. Neither `fork` nor `clone` is a CLI command. |
| Derive default | The child starts empty: no inherited outputs, no Snakemake metadata. |
| Result reuse | `--reuse-results` requests reflinks plus copied file-based Snakemake metadata. Full copy and hard links are explicit opt-in modes. Never a silent fallback. Failure leaves no partial child. |
| Inheritance direction | Parent changes flow down to live children; child changes never flow up automatically. |
| Config merge | Maps merge recursively, lists are replaced whole, an omitted key inherits. No deletion operation in v1. |
| Freeze | "Detaching from live parent inheritance." Snapshots the full effective configuration and the effective analysis-specific rule overrides. Later parent changes and new project-default keys do not apply. Shared workflow and module code stays live. Not an archival snapshot. |
| Competing rule overrides | If a parent adds an override competing with one the child already has: stop, name both, require explicit resolution. |
| Provenance | Plain `snakemake` and the Snakemolt wrapper produce the same run records. Attribute outputs only to recorded writers; otherwise report unknown or incomplete. No strict-replay promise. |
| Promote | Explicit command. Conflicts checked against the derivation baseline; live descendants previewed. On success: parent receives approved changes, child freezes at its pre-promotion state, no outputs copied. On failure: neither analysis changes. |
| Packaging | One pinned Python package containing the CLI, the workflow layer, and the docs generator. |
| Lineage storage | Tracked under `config/lineage/`. |
| Git interaction | Lifecycle commands refuse if files they would touch have uncommitted changes; they print a suggested commit but never commit. Only `save` and `workspace keep` add commits to a branch, and they show the Git commands they run. |
| Ad hoc CLI config | `--config` / `--configfile` allowed, applied last, stored separately in the run record, run flagged as divergent. |
| Scope | Core template plus a separate RNA-seq application layer. |

---

## 1. Components

| Component | Role |
|---|---|
| **`snakemolt` Python package** | Single source of truth for configuration resolution. Contains: (a) the workflow layer, (b) the CLI, (c) the docs generator. Each project pins its version; every run record stores it; the Snakefile stops on version mismatch. |
| **Workflow layer** (in the package, loaded by `workflow/Snakefile`) | Identifies the analysis, resolves configuration, applies CLI overrides, validates, runs core preflight, includes rule overrides, computes ruleorder, detects override conflicts, registers run-record handlers. Must work under plain `snakemake`. |
| **CLI** | Lifecycle: `new`, `derive`, `freeze`, `promote`, `delete`, `override`, `run`. Inspection: `show-config`, `diff`, `tree`, `trace`. Docs: `docs build`, `docs check`. |
| **Project skeleton** | Layout, `defaults.yaml`, schema, profile, `.gitignore`, docs/CI scaffolding, `AGENTS.md`, pinned package version. |
| **Docs generator + CI** | Static reader of `#:` comments; generated reference pages; CI fails when stale. |
| **Interfaces** | Modules as ordinary folders of the project; generic preflight hook; reference-data hook. |
| **RNA-seq application layer** (not core) | Suffix-chained names, stable interface files, sample/design preflight checks, SnakeReferences interface. |

---

## 2. Layout

```text
project/                                   # tracked in Git unless noted
├── AGENTS.md                              # assistant rules for #: documentation
├── README.md
├── mkdocs.yml
├── .gitmodules
├── .gitignore                             # excludes results/ and local lock/env dirs
├── .github/workflows/docs.yml             # regenerate reference; fail if stale
├── docs/
│   ├── guides/                            # hand-written
│   └── reference/                         # generated, never edited by hand
├── config/
│   ├── defaults.yaml                      # every default, incl. each module's section
│   ├── airway.yaml                        # root analysis: overrides only
│   ├── airway_fdr001.yaml                 # parent: airway + its overrides
│   └── lineage/
│       └── airway_fdr001.yaml             # derivation baseline + freeze/promote events
├── workflow/
│   ├── Snakefile                          # loads the layer, imports modules, defines targets
│   ├── profiles/default/config.yaml       # shared conda prefix, deployment method
│   ├── schemas/config.schema.yaml
│   ├── modules/<module>/                  # ordinary folders, official workflow layout
│   ├── rules/                             # project rules + <analysis>.smk overrides
│   ├── envs/
│   └── scripts/
└── results/                               # NOT tracked
    └── <analysis>/                        # working directory
        ├── Snakefile -> ../../workflow/Snakefile
        ├── config.yaml -> ../../config/<analysis>.yaml
        ├── modifications.smk -> ../../workflow/rules/<analysis>.smk   # only if it exists
        ├── profiles -> ../../workflow/profiles                        # Proposed, see §11
        ├── .snakemake/                    # Snakemake state
        ├── .runs/                         # run records, inherited parent records
        ├── logs/
        ├── benchmarks/
        └── results/<module>/…             # outputs, one directory per module
```

- The outer `results/` groups working directories; the inner `results/` is the output root seen by rules.
- Links are entry points only. The workflow layer resolves configuration and overrides through the lineage, never by following links into another analysis's directory.
- A frozen analysis keeps the same layout; its config and rule files hold the snapshot instead of deltas.
- Raw inputs and reference releases are selected through configuration and never duplicated by `derive`.

| Information | Where it lives |
|---|---|
| Defaults, analysis settings, current parent or historical `frozen_from`, rule overrides | Tracked: `config/`, `workflow/rules/` |
| Derivation baseline, freeze and promote events | Tracked: `config/lineage/<analysis>.yaml` |
| Effective settings and revisions of each run; output-writer evidence | Untracked: `results/<analysis>/.runs/` |
| Snakemake rerun metadata | Untracked: `results/<analysis>/.snakemake/` (only `metadata/` is copied on reuse) |

---

## 3. Analysis model

### 3.1 Identity and naming (Agreed)
- Working-directory name = config-file stem = rule-name suffix.
- Pattern: letters, digits, `_`; starts with a letter. `defaults` and `lineage` are reserved.
- Names describe the analysis or its change (`airway`, `airway_fdr001`, `airway_2pass`), not dates or versions.
- The workflow layer checks at load time that the working-directory name matches the `config.yaml` link target.

### 3.2 Reserved keys
- `parent: <name>` → live child.
- `frozen_from: <name>` → frozen; value may be null for a frozen root (**Proposed**).
- Neither → live root over `defaults.yaml`.
- Reserved keys are removed before validation and never passed to modules.

### 3.3 Resolution (identical in the workflow layer and the CLI)

```text
resolve(A):
  f = config/A.yaml
  if "frozen_from" in f: base = {}                 # snapshot: no parent, no defaults
  elif "parent" in f:    base = resolve(parent)    # a frozen parent yields its snapshot
  else:                  base = config/defaults.yaml
  return deep_merge(base, f minus reserved keys)
# maps merge recursively; lists replaced whole; no deletion; cycles and missing parents are errors
```

Then, in order:
1. Re-apply CLI `--config` / `--configfile` values last; store them separately; flag the run as divergent.
2. Validate.
3. Run preflight checks.

### 3.4 Validation
- JSON Schema in `workflow/schemas/config.schema.yaml`, composed from module schemas; `additionalProperties: false` to catch misspelled keys.
- Always call Snakemake's `validate()` with `set_default=False`; otherwise schema defaults would be injected and break freeze.
- If shared code later requires a key absent from a frozen snapshot, validation fails and names the key; the analyst migrates the snapshot by hand (no migrate command in v1).
- Defaults come only from `config/defaults.yaml`. **Proposed:** CI checks that `defaults.yaml` covers every module schema.

### 3.5 Preflight (core hook; RNA-seq checks in the application layer)

| Condition | Severity |
|---|---|
| Invalid enumerated value (aligner, STAR mode, trimmer, layout) | Error, names the setting |
| Reference root unset or required reference file missing | Error (or build, with `BUILD_REFERENCES`) |
| Sample with FASTQ files but no value for a design factor | Error |
| Metadata-table row without FASTQ files | Warning; run proceeds |

---

## 4. Rule overrides

- **Naming (Agreed):** analysis `A` overrides shared rule `R` with `use rule R as R_A with:`. To extend the parent's version: `use rule R_P as R_A with:`. Names end with the analysis that owns them.
- **Inclusion:** a live analysis includes override files along its chain in ancestor-to-child order, stopping at the nearest frozen ancestor; a frozen analysis includes only its own file. Only files that exist are included. A parent never reads its children's overrides.
- **Ordering (Proposed):** the workflow layer computes `ruleorder` at load time, newest version first, instead of writing it into files.
- **Conflict detection (Agreed behavior, Proposed mechanism):** each override of `R` must extend the newest version of `R` defined earlier in the chain. Otherwise the run stops and names both versions. Explicit resolutions: rebase onto the parent's version, or mark the override `#: @supersedes: R_P`. Detection uses a static scan of `use rule … as …` lines (same parser as the docs generator) and runs in the workflow layer, so plain `snakemake` stops too.
- **Freeze (Proposed):** ancestor overrides are copied verbatim into `workflow/rules/A.smk`, keeping their rule names, inside marked blocks.
- **Warning (Agreed):** an override that replaces a rule's command rather than modifying it with `with:` no longer receives corrections to the shared rule.
- **Helper:** `snakemolt override A R` appends a stub extending the newest version of `R` in `A`'s chain.

---

## 5. Lifecycle commands

All lifecycle commands: take a project-level lock (**Proposed**); refuse if files they would touch have uncommitted changes; never commit (`save` and `workspace keep` do, see [decisions](decisions.md#workspaces-2026-12-22)); print a suggested commit message.

| Command | Preconditions | Result on success | On failure |
|---|---|---|---|
| `new A` | `A` valid and unused | `config/A.yaml` (overrides only), working directory with links | Nothing created |
| `derive P C` | `P` exists; `C` valid and unused | `config/C.yaml` with `parent: P`; working directory with links; `config/lineage/C.yaml` with baseline (P's effective config + override files at this moment, project commit, date). No outputs, no metadata. | Nothing created |
| `derive P C --reuse-results` | As above, plus: `P` not running; `P` has no incomplete outputs; reflink works between the actual source and destination | As above, plus reflinked working tree, copied `.snakemake/metadata/`, preserved mtimes, rebased internal links, P's run records copied under `.runs/inherited/`, a derivation record naming the transfer method | Nothing created; reports estimated full-copy size |
| `derive … --reuse-results` with explicit full-copy or hard-link mode | Explicit opt-in | Same, by full copy or hard links; hard-link mode warns that writes made in place reach both analyses | Nothing created |
| `run A [snakemake args]` | — | `snakemake --snakefile workflow/Snakefile --directory results/A [args]` | — |
| `freeze A` | `A` live | `config/A.yaml` = full effective config + `frozen_from:`; ancestor overrides copied into `rules/A.smk`; event in `config/lineage/A.yaml` | Nothing changes |
| `promote C` | `C` live; parent live; no conflicts against the baseline (or all resolved explicitly) | First: preview of parent and every live descendant whose effective config or overrides would change (optional dry-run job summary). Then, atomically: parent receives C's keys and override blocks (renamed to the parent's suffix); C frozen at its pre-promotion state with `frozen_from: parent`; events recorded in both lineage files. No outputs copied. | Neither analysis changes |
| `delete A` | `A` has no live children (freeze them first) | Removes `config/A.yaml`, `rules/A.smk`; working directory removed only with an explicit flag; lineage of frozen children keeps the historical name | Nothing changes |
| `override A R` | — | Appends an override stub (see §4) | — |

**Inspection**
- `show-config A`: effective configuration with the origin of each value (defaults, ancestor, own file, frozen snapshot, CLI).
- `diff A B`: current effective configurations; `--recorded` compares the last recorded runs. Given two output paths, traces each to its producing run and compares those runs' configurations.
- `tree`: whole lineage, live/frozen state, divergent last runs flagged.
- `trace PATH`: writer state and run record of an output.

**Version 1 limits (Proposed)**
- `promote` stops for a manual merge when the child's override extends an override the parent still has.
- No promotion into `defaults.yaml`; no promotion into a frozen parent.
- Deferred: `rename`, unfreeze, re-parenting, config migration command, `make-test` (semantics undefined), `verify` (evaluation only).

---

## 6. Result-reuse contract

- **Copied:** the whole working directory except links (recreated) and `.snakemake/` state other than `metadata/` — not locks, incomplete markers, logs, conda envs, shadow, or containers.
- **Preserved:** modification times of copied files.
- **Links:** relative internal links resolve within the child; absolute links into the parent are rebased; links to external inputs and reference releases keep their targets. Reuse does not isolate the child from later changes to external inputs.
- **Atomicity:** stage the child in a hidden temporary directory under `results/`, write lineage and config last, then rename into place.
- **Attribution:** inherited outputs keep the parent's writer evidence as it stood at derivation; a later parent run never becomes the writer of a child's inherited output.
- **Requirements on the workflow:** file-based persistence only (database backend not supported); default rerun triggers; settings reach rules through `input` or `params`. A script that reads `config` directly can leave a stale output in place.

---

## 7. Run records and provenance

- Handlers are registered in the main Snakefile (`onstart`, `onsuccess`, `onerror`), so modules cannot override them and plain `snakemake` and the wrapper behave identically.
- **Format (Proposed):** one YAML file per run in `.runs/` (timestamp + short id), plus a patch file when there are uncommitted changes.

**Fields**
- Run id, analysis, start/end time, outcome: running, succeeded, failed, interrupted.
- Lineage at run time and frozen state.
- Targets, Snakemake version, `snakemolt` version, rerun triggers.
- CLI overrides (stored separately) and the divergent flag.
- Effective configuration.
- Project and module commits, dirty flags, patch including untracked files.
- Samples with size and mtime of their starting files (diagnostic, not proof of identity); checksum of the metadata table.
- Reference manifests read: name and digest.
- Software: hash of each environment specification; container image (digest if pinned).
- Finished jobs and their declared outputs, taken from Snakemake's log.

**Writer states**
- `recorded`: written by a run of this analysis.
- `inherited`: written by a parent run before derivation.
- `incomplete`: marked incomplete by Snakemake or left by an interrupted run.
- `unknown`: no supporting evidence (hook bypass, manual edit, missing log).

An output is never attributed to the latest run without evidence. A record left open by a killed run is closed by the next run from the log path saved at `onstart`, attributing only jobs logged as finished.

**No record is written for:** dry runs; runs with nothing to be done; `--no-hooks` runs (the workflow layer warns at load time).

---

## 8. Modules, environments, containers

- **Modules:** ordinary folders in `workflow/modules/<module>/`, tracked by the project (no Git submodules), official layout. Imported with `module m: snakefile: <anchored path>, config: config` and `use rule * from m as m_*`, without a path prefix. Outputs under `results/<module>/`; file names are the interface between modules. Project Snakefile defines top-level targets.
- **Defaults:** `config/defaults.yaml` holds every module's section, since modules ignore their own `configfile:` when imported with `config:`.
- **Remote modules:** allowed only pinned to a tag or commit, with the commit recorded in each run.
- **Environments:** one per module, in the module's `workflow/envs/`; a rule with conflicting or fast-changing tools may declare its own. One shared conda prefix per project, set in the profile.
- **Containers:** one image for the workflow, referenced by digest; `--software-deployment-method conda apptainer` where used.
- **Snakemake version:** pinned with `min_version`.

---

## 9. Documentation system

- **Comment grammar**
  - `#: @module:` — describes the file.
  - Rule block: `@summary` (required), `@tags`, optional method, assumptions, limitations.
  - Block above a named input/output: what the data are, their format, optional `Columns:`; never repeats paths.
- **Generator:** static only, never evaluates Python. Marks unresolvable expressions (input functions) as unresolved. One Markdown page per Snakefile in `docs/reference/`, stable anchors, indexes by rule name and by tag. Pages for `use rule … with:` link to the original rule and list modifications. Deterministic output.
- **CI fails on:** stale pages, orphaned comments, missing summaries (except rules on an explicit exception list).
- **CI warns on:** undocumented inputs/outputs; unsupported forms (multi-line, positional, `expand()`, `unpack()`).
- **Coverage:** counts of documented, warned, and unreadable rules and declarations; each rule counted once in its defining file; overrides counted apart.
- **Site:** MkDocs, with hand-written guides in `docs/guides/`.
- **Assistant drafting:** rules in `AGENTS.md`; every scientific description reviewed by an analyst.

---

## 10. RNA-seq application layer (not core)

- **Suffix-chained names:** optional convention; ambiguity resolved by `ruleorder` or wildcard constraints.
- **Stable interface files:** e.g. `results/alignment/{sample}.bam` as a relative symlink selected by configuration; trimmed reads at a fixed path. Must stay relative so reuse rebases correctly.
- **Sample/design preflight:** sample discovery from FASTQ names; metadata-table comparison (severities in §3.5).
- **Reference interface (SnakeReferences):** config section with reference root, species, release, tool version, build parameters (e.g. STAR overhang) selecting an index. Preflight checks required files; with `BUILD_REFERENCES`, runs SnakeReferences in the release directory. Each build writes a manifest (file checksums + reference-workflow commit); run records store manifest name and digest.

---

## 11. Phase 0 — Snakemake behaviors to confirm before coding

Checked against the Snakemake v9.27.1 source; nothing yet confirmed by running Snakemake.

| Behavior | Evidence | Consequence |
|---|---|---|
| A symlinked Snakefile is made absolute, not resolved | `src/snakemake/api.py:444` (`absolute()`); `sourcecache.py:194-195` | [INFERRED] Relative `include:`, `conda:`, `script:` and module paths resolve inside the analysis directory. The workflow layer must anchor them to the real project path. **Main risk.** |
| Workflow profile search: `profiles/default` relative to cwd and to the Snakefile's unresolved parent | `src/snakemake/cli.py:1913-1924` | [INFERRED] Plain `snakemake` inside `results/A` would not find the profile; envs rebuilt per analysis. Mitigation: `profiles` link in each working directory. |
| `--config` re-applied after each `configfile:`; initial config = CLI overrides | `src/snakemake/workflow.py:257`, `1806-1834` | [VERIFIED in source] Resolver must re-apply CLI overrides last. |
| `validate()` injects schema defaults by default | `src/snakemake/utils.py:25` | [VERIFIED in source] Always `set_default=False`. |
| `onstart` skipped for dry runs and `--no-hooks`; "nothing to be done" returns before it | `src/snakemake/workflow.py:1491-1501` | [VERIFIED in source] Defines no-record cases. |
| Handlers registered only from the main Snakefile | `src/snakemake/workflow.py:1747-1761` | [VERIFIED in source] Modules cannot override provenance hooks. |
| Rerun triggers exposed on the workflow object | `src/snakemake/workflow.py:583-585` | Record them per run. |
| Copied metadata valid in another working directory; location of locks and incomplete markers; `ruleorder` callable from Python at load; ambiguity error content; metadata timestamps usable for attributing killed runs | — | [UNVERIFIED] Confirm with a three-rule test project. |

---

## 12. Build order (when coding starts)

1. Phase 0 three-rule test project.
2. Package skeleton; resolver and workflow layer; `show-config`, `tree`.
3. `new` and plain `derive` (with lineage files).
4. Run records.
5. `freeze`.
6. `derive --reuse-results` (reflink, then explicit full-copy and hard-link modes).
7. `promote`.
8. Docs generator and CI.
9. `diff` and `trace`.
10. RNA-seq application layer port.

---

## 13. Still open (not blocking)

- What `make-test` creates.
- Location of the shared conda prefix (depends on the Phase 0 profile check).
- Exact schemas of run-record and lineage files.
- Paper: fold this structure into the existing **Snakemolt** section of `Snakemake paper.Rmd` without changing the paper's section structure.
