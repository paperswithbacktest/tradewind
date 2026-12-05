"""Junction check of the public daily series against the catalogue's last points.

    # the catalogue read through pwb-toolbox (Hugging Face), the publishers asked once each
    python tools/check_public_series.py
    # the catalogue from a file (symbol, date, close), e.g. on a machine without pwb-toolbox
    python tools/check_public_series.py --catalogue bonds.csv --symbols DE10Y CA10Y

For every symbol of ``public_prices.PUBLIC_SERIES`` (the 10-year yields by default, ``--symbols``
to choose), the public series is read the way the paper trading reads it (declared
User-Agent, requests spaced per host, a cache under ``--cache``), then ``splice_public`` is run
against the catalogue's rows. Printed per symbol: the junction factor ``k`` and its offset, the
median and largest gap over the checked days (the splice's own thresholds decide ``filled`` or
``refused``), the gap in basis points of yield on the checked days, and the catalogue's *last*
bar against the public value of the same day (in % of price and in basis points of yield).
Read-only: nothing is written but the cache. Exit code 1 when a junction is refused.
"""

from __future__ import annotations

import argparse
import datetime as _dt
import os
import sys
import tempfile

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, os.environ.get("TRADEWIND_SRC") or os.path.join(os.path.dirname(HERE), "src"))

import pandas as pd

from tradewind.live.daily.public_prices import (
    PUBLIC_SERIES,
    PublicClient,
    splice_public,
)

YIELDS = [s for (d, s), spec in PUBLIC_SERIES.items() if spec.unit == "yield"]


def catalogue(dataset: str, symbols: list[str], path: str | None) -> pd.DataFrame:
    if path:
        frame = pd.read_csv(path)
    else:
        from pwb_toolbox import datasets as pds  # optional: only this script needs it

        frame = pds.load_dataset(dataset, symbols)
    frame = frame[frame["symbol"].isin(symbols)].copy()
    frame["date"] = frame["date"].astype(str).str[:10]
    return frame


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description=__doc__.split("\n", 1)[0])
    ap.add_argument("--symbols", nargs="*", default=YIELDS)
    ap.add_argument("--catalogue", help="csv with symbol, date, close (default: pwb-toolbox)")
    ap.add_argument("--session", default=_dt.date.today().isoformat())
    ap.add_argument("--cache", default=os.path.join(tempfile.gettempdir(), "tradewind-public-check"))
    args = ap.parse_args(argv)
    specs = {s: spec for (d, s), spec in PUBLIC_SERIES.items() if s in args.symbols}
    client = PublicClient(args.cache, args.session, log=lambda *a: None)
    refused = 0
    for dataset in sorted({spec.dataset for spec in specs.values()}):
        names = [s for s, spec in specs.items() if spec.dataset == dataset]
        rows = catalogue(dataset, names, args.catalogue)
        for s in names:
            spec, mine = specs[s], rows[rows["symbol"] == s].sort_values("date")
            if mine.empty:
                print(f"{s}: not in the catalogue")
                continue
            last_day, last_px = str(mine["date"].iloc[-1]), float(mine["close"].iloc[-1])
            start = (_dt.date.fromisoformat(last_day) - _dt.timedelta(days=120)).isoformat()
            try:
                pub = client.read(spec, start)
            except Exception as exc:  # noqa: BLE001 - said, the next symbol is checked
                print(f"{s}: {spec.label} not read: {exc}")
                refused += 1
                continue
            _, done = splice_public(mine, pub, spec, args.session)
            same = pub.set_index("date")["value"].get(last_day)
            if same is None:
                tail = f"no {spec.label} value on {last_day}"
            else:
                gap = last_px / spec.to_catalogue(float(same)) - 1.0
                tail = f"last bar {last_day}: {gap:+.3%} of price"
                if spec.unit == "yield":
                    tail += f", {(spec.yield_of(last_px) - float(same)) * 100:+.1f} bp of yield"
            bp = done.yield_gap_bp
            print(f"{s} <- {spec.label}: {done.status}, k {done.factor:.5f} (offset {done.offset:.2%}), "
                  f"median gap {done.median_gap:.3%}, max {done.max_gap:.3%} over {done.checked_days} days"
                  + (f" ({bp['median']:.1f} bp median, {bp['max']:.1f} bp max)" if bp else "")
                  + f"; {tail}; public to {pub['date'].iloc[-1]}" + (f" -- {done.reason}" if done.reason else ""))
            refused += done.status == "refused"
    return 1 if refused else 0


if __name__ == "__main__":
    sys.exit(main())
