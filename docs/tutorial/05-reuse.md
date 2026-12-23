---
chapter: 5
---

# 5. Reusing a parent's results

A child made with `derive` starts with no results, so its first run repeats every step, even the steps whose settings are the same as its parent's. In chapter 2, `long_words` ran all 6 steps. That was needed there, because its counting setting changed. But a child that only changes the last step of a long workflow shouldn't have to recompute the first ones.

`derive --reuse-results` starts the child from its parent's outputs and Snakemake metadata. Snakemake then reruns only the steps whose settings, code or inputs differ in the child.

## Bring the parent up to date

Reuse starts from the parent's results as they are, so first make `base` current. Chapter 4 changed its `top_n` to 2 without running it:

```bash { .copy title="Run in terminal" }
snakemolt run base -c1
```

```output title="Expected output"
...
2 of 2 steps (100%) done
...
```

Say you also saved a note next to `base`'s results, a file the workflow didn't make:

```bash { .copy title="Run in terminal" }
echo "Checked by hand: the counts look right." > results/base/notes.txt
```

## See what reuse would take

Plan a child `top10` that keeps the ten most frequent words. Only the last step reads `top_n`, so the word counts of `base` can be reused as they are. Ask first what reuse would transfer, without changing anything:

```bash { .copy title="Run in terminal" }
snakemolt derive base top10 --reuse-results --dry-run
```

```output title="Expected output"
Reusing the results of 'base' (results/base):
  10 files (... kB), 0 links, 5 Snakemake metadata records, 3 run records to inherit.
  reflink  ...
  copy     works; needs ... kB (free: ...)
  hardlink ...
  1 file(s) without current Snakemake metadata stay behind (notes.txt): Snakemake could not tell whether they are up to date, so the child's run rebuilds the ones that are outputs.
```

Read the three method lines before choosing how to create a child. The probe checks the filesystem holding the results.

| Option | How the child's file starts | What happens when either analysis edits the file in place |
| --- | --- | --- |
| `--reuse-results` | A copy-on-write clone (reflink). Requires filesystem support. | Only changed blocks need new storage. Each analysis sees its own contents. |
| `--copy` | An ordinary independent copy. Budget space for all copied files. | Only the edited copy changes. |
| `--hardlink` | A second name for the same file on disk. Requires hard-link support. | Both names see the edit. Replacing a file creates a separate file, while writing through an existing link changes both. |

You can also ask for a dry run of the hard-link method. Read the `hardlink` line for the probe result on your filesystem.

```bash { .copy title="Run in terminal" }
snakemolt derive base top10 --hardlink --dry-run
```

```output title="Expected output"
Reusing the results of 'base' (results/base):
...
  hardlink ...
...
```

Omitting `--dry-run` would create the child with hard links. For the next step we will use independent copies.

The last line explains why your note stays behind. For each job, Snakemolt checks for a recorded writer and current Snakemake metadata for its outputs. If a sibling output lacks evidence, or an upstream output must be rebuilt, dependent results stay behind too. The eligible outputs travel with their metadata, recorded logs and writer history. That gives the child's first run enough information to decide which jobs it can skip.

## Derive with reuse

So that this page works on every filesystem, the tutorial uses `--copy`. If the dry run says reflinks work on yours, use `--reuse-results` instead: the rest of the page is the same, except that the next message says *by reflink*.

Derive `top10` from `base`, starting from a copy of its results:

```bash { .copy title="Run in terminal" }
snakemolt derive base top10 --copy
```

```output title="Expected output"
Derived 'top10' from 'base', reusing base's results by copy (10 files, ... kB, 5 metadata records).
1 file(s) without current Snakemake metadata stay behind (notes.txt): Snakemake could not tell whether they are up to date, so the child's run rebuilds the ones that are outputs.

Suggested commit (or 'snakemolt save -m MESSAGE' to commit every change):
  git add config/top10.yaml config/lineage/top10.yaml && git commit -m 'Derive top10 from base'
```

The child's working directory already holds `base`'s results:

```bash { .copy title="Run in terminal" }
ls results/top10/results/count
```

```output title="Expected output"
all.counts.tsv
s1.counts.tsv
s2.counts.tsv
s3.counts.tsv
```

`base`'s run records came along too, in `results/top10/.runs/inherited/`, so every reused file can still be traced back to the run that made it. Chapter 7 shows how.

Now set what differs, so that `config/top10.yaml` reads:

```yaml { .copy title="config/top10.yaml" }
parent: base
# Settings of top10 that differ from base:
stats:
  top_n: 10
```

Commit it:

```bash { .copy title="Run in terminal" }
git add config
git commit -qm "Derive top10 from base"
```

## Run the child

Run `top10`:

```bash { .copy title="Run in terminal" }
snakemolt run top10 -c1
```

```output title="Expected output"
...
2 of 2 steps (100%) done
...
```

Two steps instead of six: Snakemake found the reused word counts up to date and reran only the summary, whose `top_n` changed. With the example's three tiny files that saves a second; with a workflow that aligns reads for hours, it saves the hours.

Look at the result:

```bash { .copy title="Run in terminal" }
cat results/top10/results/stats/top_words.tsv
```

```output title="Expected output"
word	count
the	5
skin	4
a	3
rules	3
snake	3
and	2
files	2
grows	2
make	2
new	2
```

!!! tip "When to force a job"
    `top10` is an ordinary live child of `base`: reuse decides only what its working directory starts with. Its settings still follow `base` as in chapter 2, and the reused outputs are rebuilt whenever Snakemake finds them out of date (including when a config change or override adds a new output to a producer whose earlier outputs were reused). Keep in mind two Snakemake rerun-trigger caveats: swapping the values of two `params` of one rule, or only reordering a rule's input list (such as `samples: [s3, s2, s1]`), does not trigger a rerun automatically — force one with `snakemolt run <analysis> -R <rule>`, or derive without `--reuse-results` to start fresh.

Next: [promoting a variant into its parent](06-promote.md).
