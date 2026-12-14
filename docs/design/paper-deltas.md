# Changes to carry into the paper (after the tutorial)

The paper (`../Snakemake paper.Rmd`, `../Snakemake paper.md`) is not edited until the tutorial exists. This list collects what the implementation changed.

- **Derivation baseline** lives in tracked `config/lineage/<A>.yaml` (Rmd line 96 says "still to be specified").
- **Working-directory links** (Figure 1, Rmd lines 58–87): `workflow -> ../../workflow` replaces the `Snakefile` link; `config.yaml` and the optional `modifications.smk` links stay.
- **Run records**: samples, FASTQ size/mtime and the metadata-table checksum move out of the core record into an application-layer input manifest (md line 60).
- **Writer evidence** comes from Snakemake's metadata records, not from parsing the log; `--touch` runs are recorded with outputs in state `unknown` (Phase 0 #15).
- **Snakemake flags**: `--conda-prefix` is renamed `--software-deployment-prefix` on Snakemake's main branch; the paper cites 9.27.1, the template pins 9.27.2.
- **Small inputs**: Snakemake 9 compares input checksums for small files, so an mtime-only change doesn't trigger a rerun (relevant to the reuse discussion).
- **Forcing reruns**: `-R <shared rule>` fails with an ambiguity error once an analysis overrides that rule; name the newest version.
