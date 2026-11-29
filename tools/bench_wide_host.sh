#!/usr/bin/env bash
# The wide case of the reference benchmark (4 000 symbols x 20 years) on the data host, once the
# machine is idle. backtrader alone needs on the order of 10 to 30 min per run there, and every
# scenario runs twice on it (one timed run, one check run recording the value at every bar), so
# the whole case takes a few hours: start it with nohup, read the log, commit bench/wide-*.
#
#   git clone https://github.com/paperswithbacktest/tradewind ~/bench-tw && cd ~/bench-tw
#   git checkout <commit to time>
#   tools/bench_wide_host.sh --check          # preflight only, then a 50 x 1 year smoke run
#   nohup tools/bench_wide_host.sh > ~/bench-tw/wide.log 2>&1 < /dev/null &
#
# Preflight (refuses to start otherwise):
#   * no parity or remeasure campaign running (pm_host.sh, pm_run, pm_measure, measure_one);
#   * at least MIN_FREE_GB (default 24) of available memory, load average below half the cores;
# Both engines run under nice 19 with the same numpy and pandas: by default the parity
# campaign's venv (pwb-backtrader 1.9.78.125, numpy 2.2.4, pandas 2.3.1), read-only, BT_PY and
# TW_PY to override. Tradewind is taken from this checkout's src/, never from that venv.
set -euo pipefail
HERE="$(cd "$(dirname "$0")" && pwd)"
ROOT="$(dirname "$HERE")"
PY="${PY:-$HOME/remeasure/parity0154/venv/bin/python}"
export BT_PY="${BT_PY:-$PY}" TW_PY="${TW_PY:-$PY}"
MIN_FREE_GB="${MIN_FREE_GB:-24}"

busy=$(pgrep -fa 'pm_host\.sh|pm_run|pm_measure|measure_one|tw_parity' | grep -v pgrep || true)
if [ -n "$busy" ]; then
  echo "a campaign is running on this host; the wide case waits for it to finish:" >&2
  echo "$busy" | head -5 >&2
  exit 3
fi
free_gb=$(awk '/MemAvailable/ {printf "%d", $2 / 1048576}' /proc/meminfo)
cores=$(nproc)
load=$(awk '{print $1}' /proc/loadavg)
echo "available memory ${free_gb} GB, load ${load} on ${cores} cores"
if [ "$free_gb" -lt "$MIN_FREE_GB" ]; then
  echo "less than ${MIN_FREE_GB} GB available: not starting" >&2; exit 3
fi
if awk -v l="$load" -v c="$cores" 'BEGIN { exit !(l > c / 2) }'; then
  echo "load above half the cores: not starting (the times would not be the engines' own)" >&2; exit 3
fi
for py in "$BT_PY" "$TW_PY"; do
  "$py" -c 'import numpy, pandas, sys; print(sys.executable, sys.version.split()[0], "numpy", numpy.__version__, "pandas", pandas.__version__)'
done
"$BT_PY" -c 'import importlib.metadata as m; print("backtrader module from", m.version("pwb-backtrader") if any(d.metadata["Name"] == "pwb-backtrader" for d in m.distributions()) else m.version("backtrader"))'
echo "Tradewind from $ROOT/src at $(git -C "$ROOT" rev-parse --short HEAD)"

if [ "${1:-}" = "--check" ]; then
  # smoke run: the same scripts on 50 symbols x 1 year, both engines, the report's equality check
  tmp=$(mktemp -d)
  export TQDM_DISABLE=1 TRADEWIND_SRC="$ROOT/src"
  nice -n 19 "$TW_PY" "$HERE/bench_engine.py" --symbols 50 --years 1 --repeat 1 --json "$tmp/tw.json"
  nice -n 19 "$BT_PY" "$HERE/bench_engine.py" --engine backtrader --symbols 50 --years 1 --repeat 1 --json "$tmp/bt.json"
  "$TW_PY" "$HERE/bench_report.py" "$tmp/bt.json" "$tmp/tw.json"
  echo "preflight and smoke run passed; start the wide case without --check"
  exit 0
fi

echo "wide case started $(date -u +%FT%TZ)"
NICE=19 "$HERE/bench_reference.sh" wide
echo "wide case finished $(date -u +%FT%TZ); commit bench/wide-$(hostname -s)-*/ and copy report.md into docs/performance.md"
