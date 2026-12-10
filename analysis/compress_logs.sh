#!/usr/bin/env bash
# Compresses the raw CSV logs of a run folder (the statement: raw logs are kept, and committed gzipped).
# The analysis reads .csv and .csv.gz alike, so nothing else changes.
#   bash analysis/compress_logs.sh results/matrix_20261116_204653
set -e
folder="${1:?usage: bash analysis/compress_logs.sh <results folder>}"
for f in "$folder"/*.csv; do
  case "$f" in
    */summary_*.csv) ;;           # the summaries stay readable
    *) gzip -f "$f" ;;
  esac
done
du -sh "$folder"
