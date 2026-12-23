# `diff` finds changed shared rules and input files

`snakemolt diff FILE FILE` explains why two results differ. Until now it compared settings, private rules and scripts. If only a shared rule or an input file had changed between the two runs, it reported no differences, which was misleading.

It now follows both files back to the input files and names each rule whose code differs and each input with different content. Only what the two files were really made from is listed. It also works for results you already have.

- Snakemake records no checksum of folders and of files above 1 MB. If such an input changed since one of the results was made, it is listed under *May differ*.
- `snakemolt diff --recorded A B` now says if shared workflow files changed between the two runs, with the Git command that shows how.

See [Compare two results](../../tutorial/07-diff-and-trace.md#compare-two-results).
