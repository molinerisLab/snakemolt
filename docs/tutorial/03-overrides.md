# 3. Changing a rule for one analysis

Some variants need more than a different setting: a rule that reads another input, or an extra step. An analysis can override a shared rule in its own rule file. The shared workflow and the other analyses don't change.

Derive an analysis that ignores stop words such as *the* and *a*:

```console
$ snakemolt derive base no_stopwords
...
$ git add config
$ git commit -qm "Derive no_stopwords from base"
$ snakemolt override no_stopwords count_words
Appended 'use rule count_words as count_words_no_stopwords with:' to workflow/rules/no_stopwords.smk (extends the shared rule 'count_words').

Suggested commit (snakemolt never commits):
  git add workflow/rules/no_stopwords.smk && git commit -m 'no_stopwords: override count_words'
$ cat workflow/rules/no_stopwords.smk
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

Replace the stub with an override that counts words from a cleaned copy of each sample, and a new rule that makes that copy. A rule an analysis adds carries the analysis name, here `clean_no_stopwords`:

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

```console
$ git add workflow/rules
$ git commit -qm "no_stopwords: count words without stop words"
$ snakemolt run no_stopwords -c1
...
9 of 9 steps (100%) done
...
$ cat results/no_stopwords/results/stats/top_words.tsv
word	count
skin	4
rules	3
snake	3
```

The other analyses don't see the override. For `base`, nothing changed and there's nothing to run:

```console
$ snakemolt run base -c1
...
Nothing to be done...
...
```

Next: [freezing and checking](04-freeze-and-check.md).
