"""End-to-end test of a Tradewind release with pwb-toolbox, before it goes to PyPI.

    # the 0.0.3 candidate: Tradewind main, pwb-toolbox #98 (feat/load-futures), the cases of
    # tools/release/e2e_cases.tsv, in a throwaway directory under /tmp
    python3 tools/release/e2e.py --expect-version 0.0.3

    # after publication: the same cases on the wheel PyPI serves
    python3 tools/release/e2e.py --tradewind "tradewind==0.0.3" --expect-version 0.0.3

What it does, with nothing but the standard library on the calling side:

1. builds the Tradewind wheel from ``--tradewind-ref`` of this repository (``git archive``,
   nothing checked out) and the pwb-toolbox wheel from ``--toolbox-ref`` of ``--toolbox``,
   records their sha256 (``--tradewind`` takes a wheel path or a pip requirement instead);
2. makes a clean venv (``--python``, Python 3.13 like the campaigns) with the campaign's
   pinned dependencies (``tools/oracle/env/requirements-0154.txt``: no backtrader in it), then
   pwb-toolbox without its dependencies and the Tradewind wheel; checks that ``backtrader``
   cannot be imported there -- the engine runs without it;
3. unless ``--no-backtrader``, a second venv, the oracle's: the same dependencies,
   ``pwb-backtrader`` and pwb-toolbox, no Tradewind;
4. copies the papers harness and each case's ``strategy.py`` from ``--papers`` at the case's
   ref (``git cat-file``, nothing checked out, no PDF);
5. runs every case through ``tools/oracle/measure_one.py`` (the campaign's measurement:
   the papers harness, the card unchanged, ``PYTHONHASHSEED=0``), on Tradewind, then on
   backtrader for the cases it can run, one at a time under ``nice``;
6. compares (``e2e_compare.py``, in the Tradewind venv): Tradewind against backtrader on the
   same data the same day (must be within 1e-9 relative at every bar), and both against the
   NAV the catalogue stores for the card (``Strategies-NAV`` on the Hub: overlap, correlation
   of daily returns, Sharpe, final value -- informational: the data and the toolbox moved
   since that NAV was stored, and a futures card is compared with its spot version).

Results in ``--work``: ``report.md``, ``results.json``, the NAVs, every log. Exit 1 when a
Tradewind run fails, a backtrader module is loaded in a Tradewind run, the two engines differ
beyond 1e-9, or the wheel's version is not ``--expect-version``.

Hub access: the runs read the datasets the way the catalogue does (``PWB_API_KEY`` or
``HF_ACCESS_TOKEN`` in the caller's environment, or a ``huggingface-cli login``); this script
never reads a ``.env`` file. ``Futures-Daily-Price`` is gated: the account must have accepted it.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import shutil
import subprocess
import sys
import tempfile
import time

HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.dirname(os.path.dirname(HERE))
sys.path.insert(0, os.path.join(ROOT, "tools", "oracle"))
from run import harness_paths, tree_entries

DEFAULT_PAPERS = os.path.expanduser("~/dev/pwb/papers")
DEFAULT_TOOLBOX = os.path.expanduser("~/dev/pwb/pwb-toolbox")
REQUIREMENTS = os.path.join(ROOT, "tools", "oracle", "env", "requirements-0154.txt")
ORACLE_ENGINE = "pwb-backtrader==1.9.78.125"   # the reference engine of the campaigns
CLEAR_ENV = ("PYTHONPATH", "PWB_ENGINE", "PWB_BACKTEST_ENGINE", "TRADEWIND_SRC", "TW_ORACLE_EPOCH",
             "TW_ORACLE_HUB_COMMITS", "VIRTUAL_ENV")


def log(msg):
    print(f"{time.strftime('%H:%M:%S')} {msg}", flush=True)


def sh(cmd, **kw):
    log("$ " + " ".join(str(c) for c in cmd))
    return subprocess.run([str(c) for c in cmd], check=True, **kw)


def sha256(path):
    h = hashlib.sha256()
    with open(path, "rb") as fh:
        for b in iter(lambda: fh.read(1 << 20), b""):
            h.update(b)
    return h.hexdigest()


def resolve(repo, ref):
    return subprocess.run(["git", "-C", repo, "rev-parse", ref], capture_output=True, text=True,
                          check=True).stdout.strip()


def build_wheel(repo, ref, dest, python):
    """The wheel of ``repo`` at ``ref``, built from a ``git archive`` of that commit."""
    sha = resolve(repo, ref)
    src = os.path.join(dest, "src-" + os.path.basename(repo.rstrip("/")) + "-" + sha[:9])
    os.makedirs(src, exist_ok=True)
    archive = subprocess.run(["git", "-C", repo, "archive", "--format=tar", sha], capture_output=True,
                             check=True).stdout
    subprocess.run(["tar", "-x", "-C", src], input=archive, check=True)
    out = os.path.join(dest, "dist")
    os.makedirs(out, exist_ok=True)
    before = set(os.listdir(out))
    sh([python, "-m", "pip", "wheel", "--no-deps", "-q", "-w", out, src])
    new = sorted(set(os.listdir(out)) - before)
    if len(new) != 1:
        raise SystemExit(f"expected one new wheel from {repo}@{ref}, got {new}")
    path = os.path.join(out, new[0])
    return {"repo": repo, "ref": ref, "commit": sha, "wheel": path, "sha256": sha256(path)}


def make_venv(path, python, requirements, extra, no_deps):
    sh([python, "-m", "venv", path])
    py = os.path.join(path, "bin", "python")
    sh([py, "-m", "pip", "install", "-q", "--upgrade", "pip"])
    sh([py, "-m", "pip", "install", "-q", "-r", requirements, *extra])
    if no_deps:
        sh([py, "-m", "pip", "install", "-q", "--no-deps", *no_deps])
    return py


def materialize(papers, ref, paths, dest):
    """The papers harness and ``paths`` (cards' directories) at ``ref``, without PDFs or images."""
    sha = resolve(papers, ref)
    want = harness_paths(papers, sha) + sorted({os.path.dirname(p) for p in paths})
    entries = tree_entries(papers, sha, want)
    data = subprocess.run(["git", "-C", papers, "cat-file", "--batch"], capture_output=True, check=True,
                          input="".join(f"{oid}\n" for oid, _, _ in entries).encode()).stdout
    k = 0
    for oid, path, _ in entries:
        nl = data.index(b"\n", k)
        size = int(data[k:nl].split()[2])
        target = os.path.join(dest, path)
        os.makedirs(os.path.dirname(target), exist_ok=True)
        with open(target, "wb") as fh:
            fh.write(data[nl + 1: nl + 1 + size])
        k = nl + 1 + size + 1
    for p in paths:
        if not os.path.exists(os.path.join(dest, p)):
            raise SystemExit(f"{p} is not in papers {ref} ({sha[:10]})")
    return sha


def read_cases(path, only):
    cases = []
    with open(path) as fh:
        for line in fh:
            if not line.strip() or line.startswith("#"):
                continue
            cls, ref, strategy, bt = line.rstrip("\n").split("\t")[:4]
            if only and cls not in only:
                continue
            cases.append({"class": cls, "papers_ref": ref, "strategy": strategy, "backtrader": bt == "yes"})
    return cases


def run_case(py, engine, case, tree, out_dir, timeout, nice):
    slug = os.path.basename(os.path.dirname(case["strategy"]))
    nav = os.path.join(out_dir, f"{case['class']}.{engine}.nav.json")
    logf = os.path.join(out_dir, f"{case['class']}.{engine}.log")
    env = {k: v for k, v in os.environ.items() if k not in CLEAR_ENV}
    env.update(PYTHONHASHSEED="0", TQDM_DISABLE="1", MPLBACKEND="Agg")
    cmd = ["nice", "-n", str(nice), py, os.path.join(ROOT, "tools", "oracle", "measure_one.py"),
           case["strategy"], "--engine", engine, "--nav-out", nav]
    log(f"{case['class']} on {engine}: {slug}")
    t0 = time.time()
    rec = {"class": case["class"], "slug": slug, "engine": engine, "nav": nav, "log": logf}
    try:
        with open(logf, "w") as fh:
            proc = subprocess.run(cmd, cwd=tree, env=env, stdout=subprocess.PIPE, stderr=fh, text=True, check=False,
                                  timeout=timeout)
            fh.write(proc.stdout)
        result = next((json.loads(ln[len("RESULT "):]) for ln in proc.stdout.splitlines()
                       if ln.startswith("RESULT ")), None)
        rec.update(result or {"status": "no RESULT line", "returncode": proc.returncode})
    except subprocess.TimeoutExpired:
        rec.update(status=f"timeout after {timeout} s")
    rec["wall_seconds"] = round(time.time() - t0, 1)
    log(f"  -> {rec.get('status')} in {rec['wall_seconds']} s, sharpe {rec.get('sharpe')}")
    return rec


def main():
    p = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    p.add_argument("--tradewind-ref", default="origin/main", help="ref of this repository to build")
    p.add_argument("--tradewind", default=None,
                   help="a wheel path or a pip requirement (tradewind==0.0.3) instead of building")
    p.add_argument("--toolbox", default=DEFAULT_TOOLBOX, help="a pwb-toolbox clone")
    p.add_argument("--toolbox-ref", default="origin/feat/load-futures", help="pwb-toolbox #98 by default")
    p.add_argument("--papers", default=DEFAULT_PAPERS, help="a papers clone (only git objects are read)")
    p.add_argument("--cases", default=os.path.join(HERE, "e2e_cases.tsv"))
    p.add_argument("--only", default="", help="comma-separated classes to run (default: all)")
    p.add_argument("--python", default=shutil.which("python3.13") or sys.executable,
                   help="the interpreter of the venvs (3.13, as the campaigns)")
    p.add_argument("--requirements", default=REQUIREMENTS)
    p.add_argument("--no-backtrader", action="store_true", help="skip the oracle's venv and runs")
    p.add_argument("--expect-version", default=None, help="the version the Tradewind wheel must carry")
    p.add_argument("--nav-revision", default=None,
                   help="revision of the catalogue's Strategies-NAV to compare with (default: the latest)")
    p.add_argument("--timeout", type=int, default=5400, help="seconds per run")
    p.add_argument("--nice", type=int, default=10)
    p.add_argument("--work", default=None, help="working directory (default: a new one under /tmp)")
    p.add_argument("--stop-after", choices=("build", "papers", "venvs"), default=None,
                   help="stop after a step (to check the setup without running a backtest)")
    args = p.parse_args()

    work = args.work or tempfile.mkdtemp(prefix="tw-e2e-")
    os.makedirs(work, exist_ok=True)
    out_dir = os.path.join(work, "out")
    os.makedirs(out_dir, exist_ok=True)
    only = {c for c in args.only.split(",") if c}
    cases = read_cases(args.cases, only)
    meta = {"started": time.strftime("%Y-%m-%dT%H:%M:%S%z"), "work": work, "python": args.python,
            "requirements": args.requirements, "requirements_sha256": sha256(args.requirements),
            "cases": cases}
    log(f"work directory {work}; {len(cases)} cases")

    # 1. wheels
    dist = os.path.join(work, "build")
    if args.tradewind is None:
        tw = build_wheel(ROOT, args.tradewind_ref, dist, args.python)
        tw_req = tw["wheel"]
    else:
        tw = {"spec": args.tradewind}
        if os.path.exists(args.tradewind):
            tw.update(wheel=os.path.abspath(args.tradewind), sha256=sha256(args.tradewind))
        tw_req = args.tradewind
    tb = build_wheel(args.toolbox, args.toolbox_ref, dist, args.python)
    meta.update(tradewind=tw, toolbox=tb)
    log(f"tradewind {tw.get('wheel', tw.get('spec'))} {tw.get('sha256', '')[:12]}; "
        f"pwb-toolbox {os.path.basename(tb['wheel'])} {tb['sha256'][:12]} ({tb['commit'][:9]})")
    if args.stop_after == "build":
        return finish(work, meta, [], 0)

    # 2. papers trees
    trees = {}
    for ref in sorted({c["papers_ref"] for c in cases}):
        dest = os.path.join(work, "papers-" + ref.replace("/", "_"))
        sha = materialize(args.papers, ref, [c["strategy"] for c in cases if c["papers_ref"] == ref], dest)
        trees[ref] = dest
        meta.setdefault("papers", {})[ref] = sha
        log(f"papers {ref} = {sha[:10]} -> {dest}")
    if args.stop_after == "papers":
        return finish(work, meta, [], 0)

    # 3-4. venvs
    toolbox = [tb["wheel"]]
    name, version = os.path.basename(tb["wheel"]).split("-")[:2]
    if name == "paperswithbacktest":  # cards written before the rename import pwb_toolbox
        toolbox.append(f"pwb-toolbox=={version}")
    tw_py = make_venv(os.path.join(work, "venv-tradewind"), args.python, args.requirements, [tw_req],
                      toolbox)
    probe = subprocess.run([tw_py, "-c", ("import importlib.metadata as m, tradewind, pwb; "
                            "print(tradewind.__version__, tradewind.__file__, m.version('paperswithbacktest'))")],
                           capture_output=True, text=True, check=True).stdout.split()
    no_bt = subprocess.run([tw_py, "-c", "import backtrader"], capture_output=True, check=False).returncode != 0
    pip_check = subprocess.run([tw_py, "-m", "pip", "check"], capture_output=True, text=True, check=False).stdout
    meta["tradewind_env"] = {"python": tw_py, "tradewind_version": probe[0], "tradewind_file": probe[1],
                             "toolbox_version": probe[2], "backtrader_importable": not no_bt,
                             "pip_check": pip_check.strip().splitlines()}
    log(f"Tradewind venv: tradewind {probe[0]} from {probe[1]}, pwb-toolbox {probe[2]}, "
        f"backtrader importable: {not no_bt}")
    bt_py = None
    if not args.no_backtrader and any(c["backtrader"] for c in cases):
        bt_py = make_venv(os.path.join(work, "venv-backtrader"), args.python, args.requirements,
                          [ORACLE_ENGINE], toolbox)
        has_tw = subprocess.run([bt_py, "-c", "import tradewind"], capture_output=True, check=False).returncode == 0
        meta["backtrader_env"] = {"python": bt_py, "engine": ORACLE_ENGINE, "tradewind_importable": has_tw}
    if args.stop_after == "venvs":
        return finish(work, meta, [], 0)

    # 5. runs, one at a time
    runs = []
    for c in cases:
        runs.append(run_case(tw_py, "tradewind", c, trees[c["papers_ref"]], out_dir, args.timeout, args.nice))
        if bt_py and c["backtrader"]:
            runs.append(run_case(bt_py, "backtrader", c, trees[c["papers_ref"]], out_dir, args.timeout,
                                 args.nice))
    with open(os.path.join(work, "runs.json"), "w") as fh:
        json.dump(runs, fh, indent=1)

    # 6. comparison, in the Tradewind venv (pandas, pyarrow, huggingface_hub are there)
    with open(os.path.join(work, "meta.json"), "w") as fh:
        json.dump(meta, fh, indent=1)
    rc = subprocess.run([tw_py, os.path.join(HERE, "e2e_compare.py"), work,
                         *(["--expect-version", args.expect_version] if args.expect_version else []),
                         *(["--nav-revision", args.nav_revision] if args.nav_revision else [])],
                        check=False).returncode
    return finish(work, meta, runs, rc)


def finish(work, meta, runs, rc):
    meta["finished"] = time.strftime("%Y-%m-%dT%H:%M:%S%z")
    with open(os.path.join(work, "meta.json"), "w") as fh:
        json.dump(meta, fh, indent=1)
    log(f"done: {work}/report.md" if runs else f"stopped; setup in {work}")
    sys.exit(rc)


if __name__ == "__main__":
    main()
