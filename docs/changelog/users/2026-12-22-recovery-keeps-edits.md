# Your edits survive the recovery of an interrupted command

If a command was killed halfway and you then edited one of its files, the next Snakemolt command replaced your version with the old one. It now stops, names the file and changes nothing. Move your version out of the project, run `snakemolt restore` and put your changes back.

The warning about an interrupted command now says whether `snakemolt restore` will finish it or undo it. `restore` also works when the interrupted command had removed your only analysis, and it no longer recreates the results folder of an analysis you have discarded.
