"""Report of an end-to-end release test (``tools/release/e2e.py``), run in its Tradewind venv.

    <work>/venv-tradewind/bin/python tools/release/e2e_compare.py <work> [--expect-version 0.0.3]

For each case:

* the Tradewind run: status, Sharpe, bars, time; no backtrader module loaded;
* Tradewind against backtrader, both run in this test on the same data the same day: same
  dates and every value within 1e-9 relative (spec/03) -- the gate;
* both against the NAV the catalogue stores for the card (``paperswithbacktest/Strategies-NAV``,
  slug = folder name with ``-``): bars in common, correlation of daily returns, Sharpe over the
  common dates (population standard deviation x sqrt(252), no risk-free rate, the catalogue's
  formula), ratio of the final values rebased to the first common date. Informational: the
  stored NAV was computed earlier, with an earlier toolbox, on data that has moved since; a
  futures card is compared with the spot version the catalogue stores. A row whose correlation
  is below 0.999 or whose Sharpe moved by more than 0.05 is marked "to explain".

Writes ``report.md`` and ``results.json`` in ``<work>``; exit 1 when the gate fails.
"""

from __future__ import annotations

import argparse
import json
import math
import os
import sys

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, os.path.join(os.path.dirname(HERE), "oracle"))
import itertools

from common import compare

NAV_REPO = "paperswithbacktest/Strategies-NAV"


def load_nav(path):
    if not path or not os.path.exists(path):
        return None
    with open(path) as fh:
        return json.load(fh)["log"]


def stored_navs(slugs, revision=None):
    """The catalogue's stored NAV of each slug (``{"date", "value"}`` lists), or {} offline."""
    try:
        import pyarrow.compute as pc
        import pyarrow.parquet as pq
        from huggingface_hub import snapshot_download

        root = snapshot_download(NAV_REPO, repo_type="dataset", allow_patterns=["data/*.parquet"],
                                 revision=revision)
    except Exception as exc:  # noqa: BLE001 - no access: the gate does not depend on it
        print(f"stored NAVs unavailable ({type(exc).__name__}: {str(exc)[:160]})")
        return {}
    keys = {s.replace("_", "-"): s for s in slugs}
    out = {s: [] for s in slugs}
    data = os.path.join(root, "data")
    for name in sorted(os.listdir(data)):
        t = pq.read_table(os.path.join(data, name), columns=["slug", "date", "value"])
        t = t.filter(pc.is_in(t.column("slug"), value_set=__import__("pyarrow").array(list(keys))))
        for slug, d, v in zip(t.column("slug").to_pylist(), t.column("date").to_pylist(),
                              t.column("value").to_pylist()):
            out[keys[slug]].append({"date": str(d)[:10], "value": float(v)})
    for rows in out.values():
        rows.sort(key=lambda r: r["date"])
    return {s: v for s, v in out.items() if v}


def sharpe(values):
    rets = [b / a - 1.0 for a, b in itertools.pairwise(values) if a]
    if len(rets) < 2:
        return float("nan")
    m = sum(rets) / len(rets)
    sd = math.sqrt(sum((r - m) ** 2 for r in rets) / len(rets))
    return m / sd * math.sqrt(252) if sd else float("nan")


def against_stored(run, stored):
    """Overlap statistics of a run's NAV against the stored one."""
    if not run or not stored:
        return None
    a = {str(r["date"])[:10]: r["value"] for r in run}
    b = {r["date"]: r["value"] for r in stored}
    common = sorted(set(a) & set(b))
    if len(common) < 3:
        return {"common": len(common)}
    va, vb = [a[d] for d in common], [b[d] for d in common]
    ra = [y / x - 1.0 for x, y in itertools.pairwise(va)]
    rb = [y / x - 1.0 for x, y in itertools.pairwise(vb)]
    ma, mb = sum(ra) / len(ra), sum(rb) / len(rb)
    cov = sum((x - ma) * (y - mb) for x, y in zip(ra, rb))
    sa = math.sqrt(sum((x - ma) ** 2 for x in ra))
    sb = math.sqrt(sum((y - mb) ** 2 for y in rb))
    corr = cov / (sa * sb) if sa and sb else float("nan")
    s_run, s_stored = sharpe(va), sharpe(vb)
    final_ratio = (va[-1] / va[0]) / (vb[-1] / vb[0]) if va[0] and vb[0] and vb[-1] else float("nan")
    flag = not (corr >= 0.999 and abs(s_run - s_stored) <= 0.05)
    return {"common": len(common), "first": common[0], "last": common[-1], "run_bars": len(run),
            "stored_bars": len(stored), "stored_last": stored[-1]["date"], "corr": corr,
            "sharpe_run": s_run, "sharpe_stored": s_stored, "final_ratio": final_ratio,
            "identical": all(x == y for x, y in zip(va, vb)) and len(run) == len(stored),
            "to_explain": flag}


def fmt(x, nd=3):
    return "–" if x is None or (isinstance(x, float) and math.isnan(x)) else f"{x:.{nd}f}"


def main():
    p = argparse.ArgumentParser()
    p.add_argument("work")
    p.add_argument("--expect-version", default=None)
    p.add_argument("--nav-revision", default=None, help="a revision of Strategies-NAV (default: the latest)")
    args = p.parse_args()
    with open(os.path.join(args.work, "meta.json")) as fh:
        meta = json.load(fh)
    with open(os.path.join(args.work, "runs.json")) as fh:
        runs = json.load(fh)
    by = {(r["class"], r["engine"]): r for r in runs}
    classes = [c["class"] for c in meta["cases"]]
    slugs = sorted({r["slug"] for r in runs})
    stored = stored_navs(slugs, args.nav_revision)
    meta["nav_revision"] = args.nav_revision or "latest"

    failures = []
    env = meta.get("tradewind_env", {})
    version = env.get("tradewind_version")
    if args.expect_version and version != args.expect_version:
        failures.append(f"the Tradewind wheel says {version}, expected {args.expect_version}")
    if env.get("backtrader_importable"):
        failures.append("backtrader is importable in the Tradewind venv")
    if meta.get("backtrader_env", {}).get("tradewind_importable"):
        failures.append("tradewind is importable in the backtrader venv")

    rows, results = [], []
    for cls in classes:
        tw, bt = by.get((cls, "tradewind")), by.get((cls, "backtrader"))
        res = {"class": cls, "slug": tw["slug"] if tw else None, "tradewind": tw, "backtrader": bt}
        nav_tw = load_nav(tw and tw.get("nav"))
        nav_bt = load_nav(bt and bt.get("nav"))
        if not tw or tw.get("status") != "ok":
            failures.append(f"{cls}: the Tradewind run is {tw and tw.get('status')} {tw and tw.get('error', '')}")
        if tw and tw.get("leaked_backtrader_modules"):
            failures.append(f"{cls}: backtrader modules loaded in the Tradewind run")
        engines = None
        if bt is not None:
            if bt.get("status") != "ok":
                engines = f"backtrader {bt.get('status')}"
                failures.append(f"{cls}: the backtrader run is {bt.get('status')} {bt.get('error', '')}")
            else:
                cmp = compare(nav_bt, nav_tw)
                res["engines"] = cmp
                if cmp.get("same"):
                    engines = "identical" if cmp.get("max_rel") == 0.0 else f"≤ 1e-9 (worst {cmp['max_rel']:.1e})"
                else:
                    engines = (f"DIFFER from {cmp.get('first_date') or cmp.get('ref_date')}"
                               if not cmp.get("dates_differ") else "DATES DIFFER")
                    failures.append(f"{cls}: Tradewind and backtrader differ ({cmp})")
        st = stored.get(res["slug"]) if res["slug"] else None
        res["stored_tradewind"] = against_stored(nav_tw, st)
        res["stored_backtrader"] = against_stored(nav_bt, st)
        results.append(res)
        s = res["stored_tradewind"] or {}
        stored_txt = ("not in the catalogue" if st is None else
                      f"{s.get('common', 0)} bars to {s.get('last', '–')}; corr {fmt(s.get('corr'), 4)}; "
                      f"Sharpe {fmt(s.get('sharpe_run'))} vs {fmt(s.get('sharpe_stored'))}; "
                      f"final ×{fmt(s.get('final_ratio'), 4)}"
                      + (" — identical" if s.get("identical") else "")
                      + (" — to explain" if s.get("to_explain") else ""))
        rows.append(f"| {cls} | `{res['slug']}` | {tw and tw.get('status')} | {fmt(tw and tw.get('sharpe'))} | "
                    f"{tw and tw.get('n_nav')} | {tw and tw.get('wall_seconds')} s | "
                    f"{engines or 'not run (Tradewind only)'} | {stored_txt} |")

    tw_meta, tb = meta.get("tradewind", {}), meta.get("toolbox", {})
    lines = [
        f"# End-to-end test: Tradewind {version} with pwb-toolbox {env.get('toolbox_version')}",
        "",
        f"* Started {meta.get('started')}, work directory `{meta.get('work')}`.",
        (f"* Tradewind: {tw_meta.get('commit', tw_meta.get('spec', ''))[:12]} "
        f"`{os.path.basename(tw_meta.get('wheel', '') or '')}` sha256 `{tw_meta.get('sha256', '')[:16]}…`, "
        f"loaded from `{env.get('tradewind_file')}`."),
        (f"* pwb-toolbox: {tb.get('ref')} = {tb.get('commit', '')[:12]} `{os.path.basename(tb.get('wheel', ''))}` "
        f"sha256 `{tb.get('sha256', '')[:16]}…`."),
        (f"* Dependencies: `{os.path.basename(meta.get('requirements', ''))}` "
        f"(sha256 `{meta.get('requirements_sha256', '')[:16]}…`); backtrader importable in the Tradewind "
        f"venv: **{env.get('backtrader_importable')}**; oracle venv: {meta.get('backtrader_env', {}).get('engine', 'none')}."),
        f"* `pip check` in the Tradewind venv: {'; '.join(env.get('pip_check', [])) or 'clean'}.",
        "* Papers trees: " + ", ".join(f"{k} = {v[:10]}" for k, v in meta.get("papers", {}).items()) + ".",
        "",
        "| class | card | Tradewind | Sharpe | bars | time | Tradewind vs backtrader (same day) | against the stored NAV (Tradewind) |",
        "|---|---|---|---|---|---|---|---|",
        *rows,
        "",
        "**Gate**: " + ("passed." if not failures else "FAILED:\n\n" + "\n".join(f"* {f}" for f in failures)),
        "",
        ("The stored-NAV column is informational: the catalogue's NAV was computed earlier, with an "
        "earlier pwb-toolbox, on data that has moved since; a futures card is compared with the spot "
        "version the catalogue stores until the futures cards are published."),
    ]
    with open(os.path.join(args.work, "report.md"), "w") as fh:
        fh.write("\n".join(lines) + "\n")
    with open(os.path.join(args.work, "results.json"), "w") as fh:
        json.dump({"failures": failures, "results": results}, fh, indent=1, default=str)
    print("\n".join(lines))
    sys.exit(1 if failures else 0)


if __name__ == "__main__":
    main()
