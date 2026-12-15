---
chapter: 5
---

# 5. Reusing a parent's results

A child made with `derive` starts with no results, so its first run repeats every step, even the steps whose settings are the same as its parent's. In chapter 2, `long_words` ran all 6 steps. That was needed there, because its counting setting changed. But a child that only changes the last step of a long workflow shouldn't have to recompute the first ones.

`derive --reuse-results` starts the child from its parent's outputs and Snakemake metadata. Snakemake then reruns only the steps whose settings, code or inputs differ in the child.

## Bring the parent up to date

Reuse starts from the parent's results as they are, so first make `base` current. Chapter 4 changed its `top_n` to 2 without running it:

```bash
snakemolt run base -c1
```

```output
...
2 of 2 steps (100%) done
...
```

Say you also saved a note next to `base`'s results, a file the workflow didn't make:

```bash
echo "Checked by hand: the counts look right." > results/base/notes.txt
```

## See what reuse would take

Plan a child `top10` that keeps the ten most frequent words. Only the last step reads `top_n`, so the word counts of `base` can be reused as they are. Ask first what reuse would transfer, without changing anything:

```bash
snakemolt derive base top10 --reuse-results --dry-run
```

```output
Reusing the results of 'base' (results/base):
  10 files (... kB), 0 links, 5 Snakemake metadata records, 3 run records to inherit.
  reflink  ...
  copy     works; needs ... kB (free: ...)
  hardlink ...
  1 file(s) without current Snakemake metadata stay behind (notes.txt): Snakemake could not tell whether they are up to date, so the child's run rebuilds the ones that are outputs.
```

The report lists the files to transfer, then the three ways Snakemolt can transfer them and whether each works on your filesystem:

- **reflink**, what `--reuse-results` uses. A reflink is a copy-on-write clone: the child's file shares the parent's data on disk until one of them changes, so reuse takes no extra space and almost no time, however large the results. Reflinks work on APFS (macOS) and on Btrfs, XFS and ZFS on Linux. On ext4, the most common Linux filesystem, the line says *does not work here*, and `--reuse-results` stops without creating anything.
- **copy** (`--copy`) makes ordinary copies. It works everywhere and needs as much free space as the files take.
- **hardlink** (`--hardlink`) makes hard links: no extra space, but the two analyses then share each file. Snakemake deletes an output before rewriting it, so a rerun doesn't touch the parent's file, but a tool that writes into an existing file changes it in both analyses.

The last line is about `notes.txt`. Reuse transfers only the outputs it can vouch for. Each needs a current Snakemake metadata record (complete, and unchanged since Snakemake wrote it) and a run record of `base` that says a real run wrote it: not `--touch`, not a run with `--no-hooks`, not a run that was killed. No other output of the same job may stay behind, since Snakemake checks a job's settings only when all its outputs have metadata, and nothing it was made from may stay behind either. With each output go its metadata record and the logs the record lists. Anything else stays behind, here your note. If a workflow output stayed behind, the child's run would make it again, and everything made from it.

## Derive with reuse

So that this page works on every filesystem, the tutorial uses `--copy`. If the dry run says reflinks work on yours, use `--reuse-results` instead: the rest of the page is the same, except that the next message says *by reflink*.

Derive `top10` from `base`, starting from a copy of its results:

```bash
snakemolt derive base top10 --copy
```

```output
Derived 'top10' from 'base', reusing base's results by copy (10 files, ... kB, 5 metadata records).
1 file(s) without current Snakemake metadata stay behind (notes.txt): Snakemake could not tell whether they are up to date, so the child's run rebuilds the ones that are outputs.

Suggested commit (snakemolt never commits):
  git add config/top10.yaml config/lineage/top10.yaml && git commit -m 'Derive top10 from base'
```

The child's working directory already holds `base`'s results:

```bash
ls results/top10/results/count
```

```output
all.counts.tsv
s1.counts.tsv
s2.counts.tsv
s3.counts.tsv
```

`base`'s run records came along too, in `results/top10/.runs/inherited/`, so every reused file can still be traced back to the run that made it. Chapter 7 shows how.

Now set what differs, so that `config/top10.yaml` reads:

```yaml title="config/top10.yaml"
parent: base
# Settings of top10 that differ from base:
stats:
  top_n: 10
```

Commit it:

```bash
git add config
git commit -qm "Derive top10 from base"
```

## Run the child

Run `top10`:

```bash
snakemolt run top10 -c1
```

```output
...
2 of 2 steps (100%) done
...
```

Two steps instead of six: Snakemake found the reused word counts up to date and reran only the summary, whose `top_n` changed. With the example's three tiny files that saves a second; with a workflow that aligns reads for hours, it saves the hours.

Look at the result:

```bash
cat results/top10/results/stats/top_words.tsv
```

```output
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

!!! note "Reuse copies results, not settings"
    `top10` is an ordinary live child of `base`: reuse decides only what its working directory starts with. Its settings still follow `base` as in chapter 2, and the reused outputs are rebuilt whenever Snakemake finds them out of date (including when a config change or override adds a new output to a producer whose earlier outputs were reused). Keep in mind two Snakemake rerun-trigger caveats: swapping the values of two `params` of one rule, or only reordering a rule's input list (such as `samples: [s3, s2, s1]`), does not trigger a rerun automatically — force one with `snakemolt run <analysis> -R <rule>`, or derive without `--reuse-results` to start fresh.

Next: [promoting a variant into its parent](06-promote.md).
