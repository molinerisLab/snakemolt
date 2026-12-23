---
chapter: 3
---

# 3. Changing a rule for one analysis

Some variants need more than a different setting: a rule that reads another input, or an extra step. An analysis can override a shared rule in its own rule file. The shared workflow and the other analyses don't change.

## Create the analysis

Derive an analysis that will ignore stop words such as *the* and *a*:

```bash { .copy title="Run in terminal" }
snakemolt derive base no_stopwords
```

Commit it:

```bash { .copy title="Run in terminal" }
git add config
git commit -qm "Derive no_stopwords from base"
```

## Override a rule

Create an override of the shared rule `count_words` for `no_stopwords`:

```bash { .copy title="Run in terminal" }
snakemolt override no_stopwords count_words
```

```output title="Expected output"
Appended 'use rule count_words as count_words_no_stopwords with:' to workflow/rules/no_stopwords.smk (extends the shared rule 'count_words').
docs/reference/ is now out of date: run 'snakemolt docs build' and commit it (CI's 'snakemolt docs check' fails until you do).

Suggested commit (or 'snakemolt save -m MESSAGE' to commit every change):
  git add workflow/rules/no_stopwords.smk && git commit -m 'no_stopwords: override count_words'
```

You can ignore the `docs/reference/` line for now: [chapter 8](08-docs.md) explains it.

Look at the stub it wrote:

```bash { .copy title="Run in terminal" }
cat workflow/rules/no_stopwords.smk
```

```output title="Expected output"
#: @module: Rule overrides of analysis no_stopwords.

#:
#: @summary: TODO what no_stopwords changes in count_words
#:
use rule count_words as count_words_no_stopwords with:
    # Change only what this analysis needs, for example:
    # params:
    #     threshold=0.01,
    # Relative paths resolve like those of count_words; for a file of
    # your own use SM.path("scripts/..."), a path under workflow/.
```

The stub uses Snakemake's own `use rule ... with:`. Snakemolt includes `workflow/rules/no_stopwords.smk` only when it runs `no_stopwords` or one of its children, and it makes the overriding rule win over the shared one.

In a deeper family, pass the same shared rule name to `override`. The generated stub extends the most recent version in the live chain, so a grandchild can change one directive while keeping its parent’s other changes. If you deliberately base an override on an earlier version, `#: @supersedes: <active_version>` in the rule’s documentation block identifies the version you are replacing. `snakemolt check` reports a chain that skips an active version without that declaration.

Now fill it in. The override below makes `count_words` read a cleaned copy of each sample, and adds a rule that makes that copy. A rule an analysis adds carries the analysis name, here `clean_no_stopwords`. Replace the whole content of `workflow/rules/no_stopwords.smk` with:

```python { .copy title="workflow/rules/no_stopwords.smk" }
#: @module: Rule overrides of analysis no_stopwords.

#:
#: @summary: Count words after the stop words are removed
#:
use rule count_words as count_words_no_stopwords with:
    input:
        txt="results/clean/{sample}.txt",


#:
#: @summary: Remove stop words from one sample, one word per line
#:
rule clean_no_stopwords:
    input:
        txt=config["data_dir"] + "/{sample}.txt",
    output:
        txt="results/clean/{sample}.txt",
    shell:
        "tr -s ' ' '\\n' < {input.txt} | grep -vxE 'the|a|an|and|of|is' > {output.txt}"
```

Commit it:

```bash { .copy title="Run in terminal" }
git add workflow/rules
git commit -qm "no_stopwords: count words without stop words"
```

Follow one sample through the two declarations. For `s1`, the new `input.txt` of `count_words_no_stopwords` expands to `results/clean/s1.txt`. Snakemake looks for a rule with that output and schedules `clean_no_stopwords` first. The inherited counting command still reads `input.txt`, so it counts the filtered words. Naming the new input `txt` preserves the interface the shared command expects.

## Run it

Run `no_stopwords`. It has three more steps than `base`, one cleaning step per sample:

```bash { .copy title="Run in terminal" }
snakemolt run no_stopwords -c1
```

```output title="Expected output"
...
9 of 9 steps (100%) done
...
```

Look at the result:

```bash { .copy title="Run in terminal" }
cat results/no_stopwords/results/stats/top_words.tsv
```

```output title="Expected output"
word	count
skin	4
rules	3
snake	3
```

In `no_stopwords` the override replaces `count_words`: Snakemake never runs the shared rule there. If the cleaned copy of one sample couldn't be made, the run would stop with a missing-input error for `count_words_no_stopwords`, instead of quietly counting that sample with the shared rule. A rule that names the shared one in its input, as in `input: rules.count_words.output`, gets the override's output, even if the override writes it somewhere else.

The other analyses don't see the override. Run `base`: nothing changed for it, so there's nothing to do:

```bash { .copy title="Run in terminal" }
snakemolt run base -c1
```

```output title="Expected output"
...
Nothing to be done...
...
```

### Threads and cluster resources

Threads, resources and job groups set by rule name, in `workflow/profiles/default/config.yaml` or with `--set-threads`, `--set-resources` and `--groups`, also apply to every override of that rule. A profile entry for `count_words` therefore covers `count_words_no_stopwords`, and keeps working after a promotion renames the override. As in Snakemake, it wins over `threads:` and `resources:` written in a rule.

To treat one analysis differently, add an entry with the full name of its override. That entry wins, and resources it does not mention still come from `count_words`.

`--batch` and `--consider-ancient` accept the shared rule name in the same way. An input that you name in `--consider-ancient` is matched against the inputs of the override.

### Constants and helper functions

Shared rule files and the rule files of an analysis and its ancestors share one Python namespace. Give a constant or helper function that you add to `workflow/rules/no_stopwords.smk` a name of its own, such as `MIN_LENGTH_no_stopwords`. If it has the name of something defined in another of these files, inherited rules that read that name in a `lambda` or a shell command use your definition too. `snakemolt check` warns about this, and `snakemolt promote` stops until you rename one of them.

## Override a rule's script privately

The summary rule runs a Python file. To change the text in the table header for this variant, first ask Snakemolt for a private copy. Use the imported rule name you saw in the main Snakefile.

```bash { .copy title="Run in terminal" }
snakemolt override no_stopwords stats_top_words --script
```

```output title="Expected output"
Copied private script for 'stats_top_words' (from shared: workflow/modules/stats/workflow/scripts/top_words.py) to workflow/analysis_scripts/no_stopwords/stats_top_words/top_words.py.
...
```

The command copies the currently effective script and records its binding in the analysis’s `manifest.yaml`. Edit the copy at the path below. The single change to the original script is the header written by `out.write`.

```python { .copy title="workflow/analysis_scripts/no_stopwords/stats_top_words/top_words.py" }
rows = []
with open(snakemake.input.merged) as f:
    for line in f:
        word, count = line.rstrip("\n").split("\t")
        rows.append((word, int(count)))
rows.sort(key=lambda r: (-r[1], r[0]))
with open(snakemake.output.top, "w") as out:
    out.write("filtered_word\tcount\n")
    for word, count in rows[: snakemake.params.n]:
        out.write(f"{word}\t{count}\n")
```

Commit the script and its manifest together. Force the summary rule for this demonstration, then compare the first line of the two tables.

```bash { .copy title="Run in terminal" }
git add workflow/analysis_scripts
git commit -qm "Label the filtered summary"
snakemolt run no_stopwords -c1 -R stats_top_words
```

```bash { .copy title="Run in terminal" }
head -n 1 results/no_stopwords/results/stats/top_words.tsv
head -n 1 results/base/results/stats/top_words.tsv
```

```output title="Expected output"
filtered_word	count
word	count
```

A live descendant inherits this private script and can request its own copy. Each copy is a whole file. Bring later upstream edits into it explicitly. Automatic copying supports standalone local Python, R and shell scripts. A script that locates companion files via relative imports or sourcing needs attention before it can move into an analysis directory.

Next: [freezing and checking](04-freeze-and-check.md).
