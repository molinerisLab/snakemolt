---
chapter: 3
---

# 3. Changing a rule for one analysis

Some variants need more than a different setting: a rule that reads another input, or an extra step. An analysis can override a shared rule in its own rule file. The shared workflow and the other analyses don't change.

## Create the analysis

Derive an analysis that will ignore stop words such as *the* and *a*:

```bash
snakemolt derive base no_stopwords
```

Commit it:

```bash
git add config
git commit -qm "Derive no_stopwords from base"
```

## Override a rule

Create an override of the shared rule `count_words` for `no_stopwords`:

```bash
snakemolt override no_stopwords count_words
```

```output
Appended 'use rule count_words as count_words_no_stopwords with:' to workflow/rules/no_stopwords.smk (extends the shared rule 'count_words').
docs/reference/ is now out of date: run 'snakemolt docs build' and commit it (CI's 'snakemolt docs check' fails until you do).

Suggested commit (snakemolt never commits):
  git add workflow/rules/no_stopwords.smk && git commit -m 'no_stopwords: override count_words'
```

You can ignore the `docs/reference/` line for now: [chapter 8](08-docs.md) explains it.

Look at the stub it wrote:

```bash
cat workflow/rules/no_stopwords.smk
```

```output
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

Now fill it in. The override below makes `count_words` read a cleaned copy of each sample, and adds a rule that makes that copy. A rule an analysis adds carries the analysis name, here `clean_no_stopwords`. Replace the whole content of `workflow/rules/no_stopwords.smk` with:

```python title="workflow/rules/no_stopwords.smk"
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

```bash
git add workflow/rules
git commit -qm "no_stopwords: count words without stop words"
```

## Run it

Run `no_stopwords`. It has three more steps than `base`, one cleaning step per sample:

```bash
snakemolt run no_stopwords -c1
```

```output
...
9 of 9 steps (100%) done
...
```

Look at the result:

```bash
cat results/no_stopwords/results/stats/top_words.tsv
```

```output
word	count
skin	4
rules	3
snake	3
```

In `no_stopwords` the override replaces `count_words`: Snakemake never runs the shared rule there. If the cleaned copy of one sample couldn't be made, the run would stop with a missing-input error for `count_words_no_stopwords`, instead of quietly counting that sample with the shared rule. A rule that names the shared one in its input, as in `input: rules.count_words.output`, gets the override's output, even if the override writes it somewhere else.

The other analyses don't see the override. Run `base`: nothing changed for it, so there's nothing to do:

```bash
snakemolt run base -c1
```

```output
...
Nothing to be done...
...
```

## Override a rule's script privately

Snakemake's `use rule ... with:` syntax cannot replace a rule's `script:` directive. To edit a rule's executable script for one analysis (and its live descendants) without touching the shared file, run:

<!-- tutorial: skip -->
```bash
snakemolt override <analysis> stats_top_words --script
```

This copies the rule's currently effective standalone local script (the shared script, or an ancestor's private copy if one exists) into `workflow/analysis_scripts/<analysis>/stats_top_words/top_words.py` and records the binding in `workflow/analysis_scripts/<analysis>/manifest.yaml`. The original file is never edited, symlinked, or overwritten, and the copy is independent of ordinary parameter overrides.

A private script is a **whole-file replacement**: later edits to the shared or ancestor script do not merge into it automatically. In the initial release, only standalone local `.py`, `.R`, and `.sh` scripts without dynamic templates, relative/sibling imports, `__file__` lookups, or sourced companion files are copied automatically. See [chapter 6](06-promote.md#selective-promotion) for a runnable example.

Next: [freezing and checking](04-freeze-and-check.md).
