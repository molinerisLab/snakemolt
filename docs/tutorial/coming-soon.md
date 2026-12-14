<!-- tutorial: not-tested -->

# Coming soon

These features are designed and being built. Each will get a tutorial page, tested like the others, once its command is ready.

- **Reusing results.** `snakemolt derive --reuse-results` starts a child from its parent's outputs instead of from scratch, so only the steps whose settings changed run again. On filesystems that support it (APFS on macOS; Btrfs, XFS or ZFS on Linux), the copy takes no extra disk space until files change. Elsewhere, `--copy` and `--hardlink` are the fallbacks.
- **Promoting a child into its parent.** When a variant turns out better, `snakemolt promote` moves its changes into the parent. `--preview` first lists every live descendant that would change. The promoted child freezes, so its results stay explained.
- **Comparing and tracing.** `snakemolt diff` compares two analyses, or the runs that produced two outputs. `snakemolt trace` names the run that wrote a file.
- **Generated documentation.** `snakemolt docs build` turns the `#:` comments in the workflow into reference pages, and `docs check` fails when they are out of date.
