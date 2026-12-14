# Changes to carry into the paper (after the tutorial)

The paper (`../Snakemake paper.Rmd`, `../Snakemake paper.md`) is not edited until the tutorial exists. This list collects what the implementation changed.

- **Derivation baseline** lives in tracked `config/lineage/<A>.yaml` (Rmd line 96 says "still to be specified").
- **Working-directory links** (Figure 1, Rmd lines 58–87): `workflow -> ../../workflow` replaces the `Snakefile` link; `config.yaml` and the optional `modifications.smk` links stay.
- **Run records**: samples, FASTQ size/mtime and the metadata-table checksum move out of the core record into an application-layer input manifest (md line 60).
- **Writer evidence** comes from Snakemake's metadata records, not from parsing the log; `--touch` runs are recorded with outputs in state `unknown` (Phase 0 #15).
- **Snakemake flags**: `--conda-prefix` is renamed `--software-deployment-prefix` on Snakemake's main branch; the paper cites 9.27.1, the template pins 9.27.2.
- **Small inputs**: Snakemake 9 compares input checksums for small files, so an mtime-only change doesn't trigger a rerun (relevant to the reuse discussion).
- **Forcing reruns**: `-R <shared rule>` fails with an ambiguity error once an analysis overrides that rule; name the newest version.

## Added 2026-12-14, from a comparison with the paper draft (Claude Doc, rev 3121)

These are differences the code makes on purpose. The sections named are the paper's.

- **Freeze no longer reads the defaults** ("Variants and lineage": "a frozen variant still reads the project defaults first, so that keys added later by the shared code reach it"). A frozen analysis is a full snapshot: it reads neither its parent nor `config/defaults.yaml`, so defaults added later don't reach it either. When newer workflow code needs a key the snapshot lacks, `snakemolt check` names it and the analyst adds it by hand. Decided 2026-12-11; see `resolve.py`.
- **Override conflicts** ("Variants and lineage": the variant's next run "stops with Snakemake's ambiguity error" and "the tool rewrites the ruleorder"). Instead the run stops when the workflow loads, with Snakemolt's own message: each override of `R` must extend the newest version of `R` earlier in the chain, unless its `#:` block says `@supersedes: <that version>`. The ruleorder is computed again at every load, from the chain's rule files, and never written to a file (`overrides.py`).
- **Promote** ("Folding a clone back"):
  - The preview lists the analyses whose effective configuration or rules change, and those that would stop on competing overrides. It does not list the jobs each would rerun; a dry run (`snakemolt run <A> -n`) does that.
  - Conflicts are compared key by key against the derivation baseline, but resolved as a whole: the command refuses, or with `--accept-conflicts` keeps every child value. The analyst cannot pick a value per key.
  - Version 1 also stops when the child's override extends a rule version the parent owns; the two `with:` blocks have to be merged by hand (`promote.py`).
- **Vocabulary**: the paper's "clone" and "cloning tool" are now `snakemolt derive`. Without options it creates a live child with no outputs; `derive --reuse-results` (or `--copy`, `--hardlink`) is the clone the paper describes.
- **Clone record**: the paper's first `.runs/` entry of a child is replaced by the `derived` section of `config/lineage/<A>.yaml` (parent, baseline configuration and override blobs, how results were reused). The parent's run records are copied to `.runs/inherited/`.
- **Not in the paper at all**:
  - commands `init`, `new`, `override` (writes the override stub), `check`, `restore` (creates the working directories a fresh clone lacks), and `run` (the paper mentions it only in passing);
  - `derive`, `freeze`, `promote` and `delete` refuse when files they read or write have uncommitted changes; `freeze`, `promote`, `delete`, `override` and `derive --reuse-results` refuse while Snakemake holds a lock on an affected analysis;
  - lifecycle commands run in a transaction (lock, journal, backups) and roll back on failure;
  - `snakemolt.toml` pins the Snakemolt version, and a run stops on a mismatch;
  - a run with `--config`/`--configfile` on the command line is recorded as *divergent*.

## Added 2026-12-14, from a code review against the paper draft

- **Config loading** ("Variants and lineage": the Snakefile "loads the files of the chain with configfile: statements"). Snakemolt merges the chain in Python (`layer.py`, `resolve.py`), drops `parent:`/`frozen_from:`, and applies `--config`/`--configfile` from the command line last. No `configfile:` statement is involved.
- **Rule files of the chain** ("Variants and lineage": "the Snakefile includes the modifications.smk of every analysis in the chain"). The Snakefile includes `workflow/rules/<A>.smk` for each analysis of the chain through `SM.override_files()`. The `modifications.smk` link in the working directory is only a shortcut for the analyst.
- **Links carried over by reuse** ("Reusing the parent's results": "a link into the parent's own directory is made relative"). A relative link stays relative. An absolute link into the parent's directory becomes an absolute link into the child's (`reuse.rebased_target`).
- **What reuse transfers**: only outputs with a current Snakemake metadata record (complete, current format, mtime equal to the record's `endtime`) that the latest run record also claims as a real write with the same record and output stamp, and only if nothing they were made from stays behind; with them go their records, the files inside a recorded `directory()` and the logs a record lists. Outputs written with `--drop-metadata`, `--touch` or `--no-hooks`, by a killed run, after `--cleanup-metadata`, or changed by hand stay behind, so do benchmarks, and so does everything made from them; the child's run rebuilds the outputs among them. The paper implies that every result is cloned, and that a file's metadata is enough to judge it: Table 3's evaluation should include partial intermediate metadata and unrecorded touches.
- **Hard links and metadata** (Table 3; "Reusing the parent's results": a hard link "stays isolated from later runs of the parent"). That holds for outputs, but Snakemake rewrites `.snakemake/metadata/` records in place, so `--hardlink` still copies the metadata. The paper should say so.
- **Params caveat** (Abstract; "Reusing the parent's results": Snakemake reruns what the changes make out of date "provided that settings reach rules through their params"). Snakemake compares the set of param values, not name-value pairs: swapping the values of two params (`low=1, high=5` to `low=5, high=1`) doesn't rerun the job. The project guide documents it; the paper should mention it briefly.
- **Promote's rule check** ("Folding a clone back": "through the clone record, it finds any key or rule that the parent has also changed since the cloning"). Keys are compared with the baseline. Rules are not: `baseline.overrides` is recorded but promote doesn't read it. Promote stops whenever the child's override extends a version the parent owns, and a parent override added since the derivation already makes the child's chain fail with competing overrides.
- **Schema validation** ("Preflight checks" presents JSON Schema `validate()` as an alternative that "can be combined"). The composed schema (`additionalProperties: false` at the top level) is checked on every run and by `snakemolt check`; a custom `preflight=` is the optional layer on top.
- **Generated reference** ("Generated reference": "a link to the rule's source"; coverage counting "those that only raise a warning and those it cannot read"). Each page names its source file as inline code, with no link and no line anchor (a link outside `docs/` would break the MkDocs site). Coverage now counts declarations read with a warning (`expand()`) apart from those it cannot read, over all rules not exempt from summaries.
- **Killed runs** ("Snakemolt": a killed run "leaves a record without an outcome, which the next run completes from the log that Snakemake keeps in .snakemake/log/"). A run's record says `outcome: running` until it ends. The next run closes it as `interrupted` once the run's process is gone (or, from another machine, once no other Snakemake lock is held), listing as writers the outputs that run had planned and that `.snakemake/metadata/` shows written in its window, as `unconfirmed`: trace, diff and reuse do not take them as evidence, since a run with `--no-hooks` in that window leaves the same traces. The log is not read.
- **Patch size**: a run's patch is capped at 5 MiB per repository; above it the record says `patch_truncated: true` and the changes cannot be restored from it. Untracked nested Git repositories are listed but not included. Worth stating in the paper.
- **Versions**: block cloning arrived in OpenZFS 2.2.0, which `reuse.py` and `decisions.md` cite; the paper cites the 2.3.0 release notes. Use one of them.
- **Repository URL**: the paper leaves Snakemolt's repository URL as a placeholder (companion repos `SnakeReferences` and `DAP` are under `github.com/molinerisLab/`); the code uses `github.com/warrok97ao/snakemolt` (`snakemolt.REPOSITORY`: the tutorial site, the README, and new projects' README and `environment.yaml`, which installs Snakemolt from Git at tag `v<version>`).

- **Overrides replace rules** (Table 1, "Rules": "ruleorder to choose between rules that make the same output"; "Variants and lineage"). A ruleorder only states a preference: when an input of the override is missing, Snakemake falls back to the shared rule, and `input: rules.R.output` binds the shared producer outright. Snakemolt removes the replaced versions from the analysis's workflow instead, so the run stops rather than mixing rules. The paper should describe overrides as replacements and say that no per-job fallback exists.

## In the paper, not built yet

- **`verify`** ("E1b"): rerun a variant from the raw reads in a temporary directory, using what its last run recorded, and compare the count matrix and the DGE table with the clone's. E1b depends on it.
- **`make-test`** ("Folding a clone back"): create a small test analysis.
- **The RNA-seq application layer** (build step 12; "Two workflows", "Preflight checks", "Suffix-chained names", "Stable interface files"): sample discovery from FASTQ names, the metadata-table checks, the input manifest, the SnakeReferences interface with `BUILD_REFERENCES` and build manifests, and the interface links. The core offers only the hooks: `snakemolt.setup(..., preflight=..., input_manifest=...)`.
- **Containers** ("Containerized execution"): the paper presents Apptainer with `--software-deployment-method conda apptainer` as Snakemolt's way to run anywhere. The skeleton's profile sets only the shared conda prefix; nothing sets up a container.
- **Evaluation**: E1a, E1b and E4 have not been run; the paper still has placeholders for their numbers, the dataset accession, versions and hardware.
