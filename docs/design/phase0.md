# Phase 0: Snakemake behaviours, checked by running Snakemake

Date: 2026-12-11. Snakemake **9.27.2** (bioconda `snakemake-minimal`), Python 3.14, macOS (APFS).
Test project: `phase0/p0/`, a three-rule workflow plus one module, with environment-variable toggles in `workflow/Snakefile`.
`phase0/run.sh` recreates the working directories and reruns every check below.

Two working directories were compared:
- **(a)** `results/Aa/`: `Snakefile -> ../../workflow/Snakefile`, `config.yaml` link, `profiles -> ../../workflow/profiles`.
- **(b)** `results/Ab/`: `workflow -> ../../workflow`, `config.yaml` link.

## Results

| # | Question | Result |
|---|---|---|
| 1 | (a) with plain relative `include:` | **Fails.** `FileNotFoundError` at the first `include:`; the base directory is `results/Aa`. |
| 2 | (a) with paths anchored on `Path(workflow.main_snakefile).resolve()` | Works. |
| 3 | (b) with plain relative paths: `include:`, `conda:`, `script:`, module `snakefile:` | Works. The base directory is `results/Ab/workflow`, which the OS resolves through the link. |
| 4 | (b), a `..` above `workflow/` (`include: "../extra.smk"`) | Works (resolved by the OS, not normalised as text). |
| 5 | Workflow profile found? | (b) from inside: yes (`workflow/profiles/default`). (a) from inside: only via the `profiles` link. From the root with `--snakefile workflow/Snakefile --directory results/X`: yes. |
| 6 | Relative `conda-prefix: ../../.envs` in the profile | Resolved against the **working directory** in every invocation style, so it points to `<project>/.envs`. |
| 7 | Conda env hash identical across (b) inside, root `--directory`, and (a) anchored? | **Yes** (`--list-conda-envs` gives the same prefix directories). |
| 8 | Metadata compatible between invocation styles | Run with (b) from inside, then dry-run from the root: "Nothing to be done". |
| 9 | `include:` inside a Python `for` loop | Works. |
| 10 | `workflow.ruleorder()` called from an imported Python module | Works. **Gotcha:** `-R step2` (naming the shared rule) raises `AmbiguousRuleException` once `step2_A` exists; `-R step2_A` works. |
| 11 | Ambiguity error without ruleorder | `AmbiguousRuleException: Rules step2 and step2_A are ambiguous for the file results/m/b.txt.` |
| 12 | Handler in an included file vs. the main Snakefile | The **last registration wins**. An included `onstart:` replaces one registered earlier in the main Snakefile. Registering Snakemolt's handlers at the end of the Snakefile keeps them. |
| 13 | Does a module get a copy of `config`? | **No, the same object.** A key set inside the module is visible in the main Snakefile. |
| 14 | Hook `log` argument | A **list** of log paths, e.g. `['.../.snakemake/log/2026-12-11T163755.509641.snakemake.log']`. |
| 15 | `--touch` | `onstart` **runs** (`workflow.touch` is `True`). Metadata records are **rewritten** with new `starttime` while the files keep their stale content. Run records must detect touch mode. |
| 16 | `--nolock` | Hooks run normally. |
| 17 | Mtime-only change of a small input (`touch data/in.txt`) | "Nothing to be done": Snakemake 9 compares stored `input_checksums` for small inputs. |
| 18 | Killed run (`kill -9` during a job) | `.snakemake/locks/0.input.lock` and `0.output.lock` remain; `.snakemake/incomplete/<b64 path>` marks the output; the output is deleted. The next real run fails with "Directory cannot be locked" until `snakemake --unlock`; afterwards it completes. Leftover locks cannot tell a running run from a killed one. |
| 19 | Metadata layout | `.snakemake/metadata/<urlsafe_b64(relative output path)>`, JSON, `record_format_version: 6`, keys: `code conda_env container_img_url endtime external_jobid incomplete input input_checksums job_hash log params record_format_version rule shellcmd software_stack_hash starttime`. The record file mtime is about the job end time. |
| 20 | Clone (`cp -cpR`, APFS clonefile) of `results/` **plus** `.snakemake/metadata` into a new working directory, same config | "Nothing to be done". Mtimes preserved. |
| 21 | Same, with a late parameter change (`step2.t`) | Exactly `step2`, `step3`, `m1_mstep` (and `all`) rerun, with reason "Params have changed". |
| 22 | Same change, clone **without** metadata | "Nothing to be done": **silently stale**, as in the paper's Table 3. |
| 23 | Rename only: `use rule step2 as step2_A` with identical params | No rerun. Renaming during freeze or promote doesn't by itself invalidate outputs. |
| 24 | CLI flags in 9.27.2 | `--conda-prefix` and `--replace-workflow-config` exist. Snakemake's main branch (post-9.27.0) renames the prefix flag to `--software-deployment-prefix`. |

## Decisions taken from these results

- **Entry point (b)**: each working directory has `workflow -> ../../workflow` and `config.yaml -> ../../config/<A>.yaml` (plus `modifications.smk` when the analysis has a rule file). The layer still anchors every path it builds on the resolved project root, so `--snakefile`/`--directory` from the root works the same.
- **Shared env prefix**: `conda-prefix: ../../.snakemolt/envs` in `workflow/profiles/default/config.yaml`.
- **Handlers** are registered by `finalize()` at the end of `workflow/Snakefile`; the scanner also refuses handler directives in `workflow/rules/*.smk`.
- **Writer evidence** comes from metadata records whose file mtime is at or after the run start; touch runs mark outputs `unknown`.
- **Lock checks** report "running or killed; run `snakemake --unlock` in results/<A> if no run is active".
- **Modules** receive the project's config dict itself, so module code must not modify it; module-internal `validate()` must use `set_default=False`.
- **Forcing a rerun** of an overridden rule: Snakemolt's docs tell users to name the newest version (`-R step2_A`).
