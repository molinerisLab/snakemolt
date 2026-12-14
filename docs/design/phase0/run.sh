#!/usr/bin/env bash
# Recreate the Phase 0 working directories in a scratch copy and rerun the checks.
# Usage: run.sh /path/to/snakemake-bin-dir   (the env's bin/, which must also contain conda)
set -euo pipefail
BIN=${1:?path to the env bin/ directory}
export PATH="$BIN:$PATH"
SRC=$(cd "$(dirname "$0")/p0" && pwd)
W=$(mktemp -d)/p0; mkdir -p "$W"; cp -R "$SRC"/. "$W"/; cd "$W"
mkdir -p results/Aa results/Ab
ln -s ../../workflow/Snakefile results/Aa/Snakefile; ln -s ../../config/Aa.yaml results/Aa/config.yaml
ln -s ../../workflow/profiles results/Aa/profiles
ln -s ../../workflow results/Ab/workflow; ln -s ../../config/Ab.yaml results/Ab/config.yaml
echo "# 1 (a) naive";      (cd results/Aa && snakemake -n 2>&1 | grep -E "FileNotFound" || true)
echo "# 2 (a) anchored";   (cd results/Aa && P0_ANCHOR=1 snakemake -n -q 2>&1 | tail -1)
echo "# 3-7 (b) envs";     (cd results/Ab && snakemake --sdm conda --list-conda-envs 2>&1 | grep yaml)
echo "# 7 root envs";      snakemake --snakefile workflow/Snakefile --directory results/Ab --sdm conda --list-conda-envs 2>&1 | grep yaml
echo "# 8 run (b), dry-run from root"; (cd results/Ab && snakemake -q >/dev/null 2>&1); snakemake --snakefile workflow/Snakefile --directory results/Ab -n 2>&1 | grep -E "Nothing"
echo "# 10 ruleorder from package"; (cd results/Ab && P0_OVERRIDE=1 snakemake -n 2>&1 | grep -E "^rule step2")
echo "# 11 no ruleorder";  (cd results/Ab && P0_OVERRIDE=1 P0_NO_ORDER=1 snakemake -n 2>&1 | grep -E "ambiguous" || true)
echo "# 12 handlers";      (cd results/Ab && rm -f .p0_onstart_*; P0_HANDLER_IN_INCLUDE=1 P0_MAIN_HANDLER_FIRST=1 snakemake -q -R step2 >/dev/null 2>&1; echo "  main first ->" $(ls .p0_onstart_*); rm -f .p0_onstart_*; P0_HANDLER_IN_INCLUDE=1 snakemake -q -R step2 >/dev/null 2>&1; echo "  main last  ->" $(ls .p0_onstart_*))
echo "# 20-22 clones";     for a in Cs:2:1 C:3:1 Cn:3:0; do IFS=: read n t m <<<"$a"; printf 'step2: {t: %s}\n' "$t" > config/$n.yaml; mkdir -p results/$n/.snakemake
  cp -cpR results/Ab/results results/$n/results 2>/dev/null || cp -pR results/Ab/results results/$n/results
  [ "$m" = 1 ] && cp -pR results/Ab/.snakemake/metadata results/$n/.snakemake/metadata
  ln -s ../../workflow results/$n/workflow; ln -s ../../config/$n.yaml results/$n/config.yaml
  echo "  $n:"; (cd results/$n && snakemake -n 2>&1 | grep -E "Nothing to be done|^rule " | tr '\n' ' '); echo; done
echo "scratch copy: $W"
