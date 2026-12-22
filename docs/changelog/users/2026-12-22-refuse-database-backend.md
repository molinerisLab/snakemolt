# Snakemake's database backend is refused

Snakemolt now stops with an explanation if you run with `--persistence-backend db`. With that option it could not see that an analysis was running, so `delete --workdir` could remove its results during the run. Run records, `trace` and result reuse did not work either.

If your profile sets this option, remove it. Outputs written with it have no run record that names them. Rerun the analysis with `--forceall` if you want to trace or reuse them.
