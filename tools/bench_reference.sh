#!/usr/bin/env bash
# The reference benchmark of spec/03: Tradewind against backtrader on the same machine, the same
# seeded bars and the same strategy classes (tools/bench_engine.py), two cases:
#   small  5 symbols x 20 years (5 040 bars)    -- seconds; CI runs it on every push
#   wide   4 000 symbols x 20 years             -- backtrader alone needs ~1 h per scenario
#
#   TW_PY=<python with numpy+pandas> BT_PY=<python of the oracle env> tools/bench_reference.sh small
#   TW_PY=... BT_PY=... tools/bench_reference.sh wide        # after the grand remeasure, idle machine
#
# backtrader runs only in BT_PY's environment (clean-room rule 2); Tradewind is taken from this
# checkout's src/. Give both environments the same numpy and pandas. Results: bench/<case>-<host>-<date>/
# (tradewind.json, backtrader.json, report.md); the report also checks the two engines' runs are
# the same backtest (account value after every next(), bar by bar), and gives each scenario's
# resident memory (one process per scenario).
#
#   NICE=10 (default) lowers the priority of both runs; SCENARIOS=idle,reader,... picks scenarios
#   (wide default: all but `daily`, the broker's stress case, an order per name per bar).
# On the data host, run the wide case through tools/bench_wide_host.sh (preflight checks).
set -euo pipefail
HERE="$(cd "$(dirname "$0")" && pwd)"
ROOT="$(dirname "$HERE")"
CASE="${1:-small}"
TW_PY="${TW_PY:-python}"
BT_PY="${BT_PY:?python of an environment holding backtrader (the oracle environment)}"
case "$CASE" in
  small) args=(--symbols 5 --years 20); tw_rep=9; bt_rep=3
         scen="${SCENARIOS:-idle,reader,rebalance,notified,indicators,daily}" ;;
  wide)  args=(--symbols 4000 --years 20); tw_rep=3; bt_rep=1
         scen="${SCENARIOS:-idle,reader,rebalance,notified,indicators}" ;;
  *) echo "case: small or wide" >&2; exit 2 ;;
esac
out="${OUT:-$ROOT/bench}/$CASE-$(hostname -s)-$(date -u +%Y%m%d)"
mkdir -p "$out"
export TQDM_DISABLE=1 TRADEWIND_SRC="$ROOT/src"
NICE="${NICE:-10}"
nice -n "$NICE" "$TW_PY" "$HERE/bench_engine.py" "${args[@]}" --scenarios "$scen" --repeat "$tw_rep" \
  --json "$out/tradewind.json"
nice -n "$NICE" "$BT_PY" "$HERE/bench_engine.py" --engine backtrader "${args[@]}" --scenarios "$scen" \
  --repeat "$bt_rep" --json "$out/backtrader.json"
"$TW_PY" "$HERE/bench_report.py" "$out/backtrader.json" "$out/tradewind.json" | tee "$out/report.md"
