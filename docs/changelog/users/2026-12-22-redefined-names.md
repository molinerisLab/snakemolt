# Snakemolt notices constants and helpers with the same name

If a variant's rule file defined a constant or helper function that its parent or a shared rule file also defines, inherited rules could use the variant's version. Promoting the variant then changed the parent's own rules without a word.

`snakemolt check` now warns about it, and `snakemolt promote` stops and names both files. Rename one of the two or make them equal. If you see the new warning, look at the results of that variant: inherited rules may have used its value.
