rows = []
with open(snakemake.input.merged) as f:
    for line in f:
        word, count = line.rstrip("\n").split("\t")
        rows.append((word, int(count)))
rows.sort(key=lambda r: (-r[1], r[0]))
with open(snakemake.output.top, "w") as out:
    out.write("word\tcount\n")
    for word, count in rows[: snakemake.params.n]:
        out.write(f"{word}\t{count}\n")
