"""Markdown report of a reference benchmark: backtrader against Tradewind, time and memory.

    python tools/bench_report.py bench/<run>/backtrader.json bench/<run>/tradewind.json

For each scenario: µs per security-bar (best of the repeats), the speed-up, the resident
memory the runs added on top of the input bars and the peak, and the equality of the two
runs. Equality is read on the account value after every ``next()`` when both files carry it
(``nav``, written by ``tools/bench_engine.py`` since the 0.0.3 benchmark), on the final value
otherwise: ``identical`` (every value equal as a float), ``≤ 1e-9`` (relative, the oracle's
tolerance of spec/03; with the cash equal at every bar, the last-bit residual of the marked
value of spec/02), or the first bar that differs.

Exit 1 if a scenario differs beyond 1e-9 relative: the two runs must be the same backtest
before their times are compared.
"""

from __future__ import annotations

import json
import sys

ORDER = ("idle", "reader", "rebalance", "notified", "indicators", "daily")
TOL = 1e-9


def compare(a: dict, b: dict) -> tuple[str, bool]:
    """(cell text, within tolerance) for one scenario of both engines."""
    if "nav" in a and "nav" in b:
        na, nb = a["nav"], b["nav"]
        if len(na) != len(nb):
            return f"NO: {len(na)} bars against {len(nb)}", False
        scale = max(1.0, max((abs(x) for x in na), default=1.0))
        worst, first = 0.0, None
        for i, (x, y) in enumerate(zip(na, nb)):
            err = abs(x - y) / scale
            worst = max(worst, err)
            if first is None and err > TOL:
                first = i
        if first is not None:
            return (f"NO: from bar {first} ({na[first]!r} vs {nb[first]!r}), worst {worst:.1e}",
                    False)
        if na == nb:
            return f"identical, {len(na)} bars", True
        n_diff = sum(1 for x, y in zip(na, nb) if x != y)
        why = ""
        if "cash" in a and "cash" in b:
            # cash equal at every bar: the orders, fills and fees are the same; only the sum
            # that marks the positions differs (spec/02, the last-bit residual of ``cash + t``)
            why = "; cash identical at every bar" if a["cash"] == b["cash"] else "; cash differs too"
        return f"≤ 1e-9 ({n_diff} of {len(na)} values differ in the last bits, worst {worst:.1e}{why})", True
    va, vb = float(a["final_value"]), float(b["final_value"])
    if va == vb:
        return "same final value", True
    same = abs(va - vb) <= TOL * max(1.0, abs(va))
    return ("final value ≤ 1e-9" if same else f"NO ({va!r} vs {vb!r})"), same


def mem(r: dict) -> str:
    if "rss_peak_mb" not in r:
        return "–"
    return f"+{r['rss_run_mb']:,.0f} / {r['rss_peak_mb']:,.0f}"


def main():
    with open(sys.argv[1]) as fh:
        bt = json.load(fh)
    with open(sys.argv[2]) as fh:
        tw = json.load(fh)
    m, mt = bt["machine"], tw["machine"]
    print(f"{bt['symbols']} symbols x {bt['bars']} bars on {m['cpu']} ({m['os']}), Python {m['python']}; "
          f"backtrader {m['engine_version']} (numpy {m['numpy']}, pandas {m['pandas']}, best of {bt['repeat']}), "
          f"Tradewind {mt['engine_version']}{' @ ' + mt['engine_commit'] if mt.get('engine_commit') else ''} (numpy {mt['numpy']}, pandas {mt['pandas']}, best of {tw['repeat']})\n")
    print("Memory: resident MB the runs added over the input bars / peak of the process "
          "(one process per scenario).\n")
    print("| scenario | backtrader µs | Tradewind µs | speed-up | backtrader MB | Tradewind MB | runs equal |")
    print("|---|---|---|---|---|---|---|")
    bad = []
    for k in ORDER:
        if k not in bt or k not in tw:
            continue
        a, b = bt[k], tw[k]
        text, ok = compare(a, b)
        if not ok:
            bad.append(k)
        print(f"| `{k}` | {a['us_per_security_bar']:.2f} | {b['us_per_security_bar']:.3f} | "
              f"×{a['us_per_security_bar'] / b['us_per_security_bar']:.1f} | {mem(a)} | {mem(b)} | {text} |")
    sys.exit(1 if bad else 0)


if __name__ == "__main__":
    main()
