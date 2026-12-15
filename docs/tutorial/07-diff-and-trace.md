---
chapter: 7
---

# 7. Comparing analyses and tracing results

Two related analyses, two tables that disagree: which settings differ between them? And which run made a file you find in a working directory? `diff` and `trace` answer from the configuration files and the run records, so you don't have to remember.

## Compare two analyses

Compare `base` with `top10`:

```bash
snakemolt diff base top10
```

```output
No differences in configuration or rule versions between base and top10.
```

`diff` compares the configuration each analysis would run with now, every value resolved, the version of each rule it uses (so rule overrides count too), the rules it adds, and effective script identities (owner, path, and SHA-256 content digest, so even an edit at the same path is shown). After the promotion, `base` and `top10` agree.

Compare `base` with `long_words`:

```bash
snakemolt diff base long_words
```

```output
Configuration (base | long_words):
  /count/min_length: 1 | 4
  /stats/top_n: 10 | 3
```

Each line is one setting, as a path into the configuration, with its value in each analysis.

## Compare what actually ran

The configuration files say what *would* run. `--recorded` compares instead what the last run of each analysis actually used, from their run records:

```bash
snakemolt diff --recorded base top10
```

```output
base: run ..., succeeded, ..., commit ...
top10: run ..., succeeded, ..., commit ...
Configuration (base | top10):
  /stats/top_n: 2 | 10
```

The two analyses agree on paper, but `base`'s results were made with `top_n: 2`, before the promotion. Run `base` to bring them up to date:

```bash
snakemolt run base -c1
```

```output
...
2 of 2 steps (100%) done
...
```

Compare the recorded runs again:

```bash
snakemolt diff --recorded base top10
```

```output
base: run ..., succeeded, ..., commit ...
top10: run ..., succeeded, ..., commit ...
No differences in configuration or rule versions between base and top10.
```

## Trace a result

`trace` takes a file in a working directory and names the run that wrote it. Trace `top10`'s summary table:

```bash
snakemolt trace results/top10/results/stats/top_words.tsv
```

```output
top10:results/stats/top_words.tsv
  writer state: recorded (matches Snakemake metadata and output stamp)
  rule: stats_top_words, recorded ... -> ...
  run: run ..., succeeded, ..., commit ...
  record: results/top10/.runs/....yaml
  Snakemake ..., Snakemolt ...
```

It names the rule, the run and its outcome, the Git commit the run started from, the run record that holds the full configuration, and the software versions. *Recorded* means the file's size, modification time and Snakemake metadata fingerprint still match what was recorded when it was written. When a manual edit or an outside run changes any of those (for example, changing the file's size or timestamp), the writer state becomes *unknown* and `trace` says why, instead of vouching for a file it can't explain.

Now trace one of the word counts that `top10` reused from `base` in chapter 5:

```bash
snakemolt trace results/top10/results/count/s1.counts.tsv
```

```output
top10:results/count/s1.counts.tsv
  writer state: recorded (matches Snakemake metadata and output stamp)
  rule: count_words, recorded ... -> ...
  run: run ..., succeeded, ..., commit ... (inherited: written in base before its results were reused)
  record: results/top10/.runs/inherited/....yaml
  Snakemake ..., Snakemolt ...
```

`top10` never ran `count_words`. The file was written by a run of `base`, and the record of that run came along with the reused results.

## Compare two results

`diff` also takes two files. It traces each one and compares the runs that wrote them. Compare the two summary tables of `long_words` and `top10`:

```bash
snakemolt diff results/long_words/results/stats/top_words.tsv results/top10/results/stats/top_words.tsv
```

```output
long_words:results/stats/top_words.tsv written by: run ..., succeeded, ..., commit ...
top10:results/stats/top_words.tsv written by: run ..., succeeded, ..., commit ...
Configuration (long_words:results/stats/top_words.tsv | top10:results/stats/top_words.tsv):
  /count/min_length: 4 | 1
  /stats/top_n: 3 | 10
```

This is the question you face with two figures made months apart: not which settings the analyses have today, but which settings made these two files. `diff --recorded` and output-based `diff` also compare recorded script identities (treating older run records without script identity fields as unknown rather than reusing incompatible hashes), and `trace` prints the managed private script path, owner, and digest when a rule ran with a private script. To get back the exact workflow code as well, check out the commit that `trace` names. If the run had uncommitted changes, `trace` also lists the patch the run record saved; apply it with `git apply`.

Next: [documentation generated from the workflow](08-docs.md).
