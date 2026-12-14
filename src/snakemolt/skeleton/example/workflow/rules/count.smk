#: @module: Count words in each sample and merge the counts.

#:
#: @summary: Count the words of one sample
#: @tags: count
#: Words are split on whitespace; case is kept.
#:
rule count_words:
    input:
        #: Text of one sample.
        txt=config["data_dir"] + "/{sample}.txt",
    output:
        #: Word counts of one sample, sorted by word; no header.
        #: Columns: word, count.
        counts="results/count/{sample}.counts.tsv",
    params:
        min_length=config["count"]["min_length"],
    shell:
        "awk -v m={params.min_length} "
        "'{{for (i = 1; i <= NF; i++) if (length($i) >= m) c[$i]++}} END {{for (w in c) print w \"\\t\" c[w]}}' "
        "{input.txt} | LC_ALL=C sort > {output.counts}"


#:
#: @summary: Sum the word counts of all samples
#: @tags: count
#:
rule merge_counts:
    input:
        #: Word counts of every sample.
        counts=expand("results/count/{sample}.counts.tsv", sample=config["samples"]),
    output:
        #: Word counts summed over samples, sorted by word; no header.
        #: Columns: word, count.
        merged="results/count/all.counts.tsv",
    shell:
        "cat {input.counts} | awk -F '\\t' '{{c[$1] += $2}} END {{for (w in c) print w \"\\t\" c[w]}}' "
        "| LC_ALL=C sort > {output.merged}"
