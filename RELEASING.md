# Releasing Tradewind

A release is a tag `vX.Y.Z` on `main`: `.github/workflows/release.yml` checks it (tag = version,
clean-room guard, ruff, pytest, build, `twine check`, the wheel in an empty venv), runs the
oracle probes and the similarity gate, then publishes to PyPI through trusted publishing. No
one uploads by hand, and nothing is tagged without Édouard's go.

## Version policy

Tradewind follows [SemVer](https://semver.org/) with the same rules as paperswithbacktest
(`pwb-toolbox/RELEASING.md`), so that one sentence covers the whole ecosystem:

| Change | Number |
|---|---|
| A break: a public name, a parameter or a default removed or changed incompatibly; a NAV that changes for a strategy that asked for nothing (the parity campaign shows it) | **major** |
| A new feature, a new opt-in model, or a **deprecation** (the old path still works and warns) | **minor** |
| A fix with no API change (same signature, same default; the result changes only where it was wrong) | **patch** |

- **0.1.0 is the release that makes Tradewind the catalogue's default engine in fact**: the
  first release after the site's worker runs the monthly catalogue on Tradewind
  (paperswithbacktest 0.2.0 / pwb-toolbox 0.1.56 made it the library's default; the worker
  switches after the monthly run that ends around 5 Dec 2026). From 0.1.0 on, the table above
  applies as written.
- Before 1.0, a break is only allowed in a minor release, after a deprecation shipped in an
  earlier minor release and announced in `CHANGELOG.md` with the version it will land in; the
  section of the breaking release opens with **Breaking**. From 1.0, a break is a major release.
- **CHANGELOG mandatory**: every pull request that changes behaviour or API adds a line under
  `## Unreleased` (**Breaking**, **New**, **Deprecated**, **Fixed**); the release pull request
  dates it as `## X.Y.Z (D Mon YYYY)`. `release.yml` refuses a tag whose version has no dated
  section.
- The catalogue pins the exact Tradewind version in `papers/runtime.lock`; a strategy that
  needs an engine behaviour declares `# requires: tradewind>=X.Y.Z` in its first line, and
  papers' CI refuses it while the lock is older. Bumping the lock is a papers pull request
  after the release is on PyPI.

## Checklist for 0.0.3

State on 29 Nov 2026, late (`main` = 912fcd2, #60 merged). Tick in the release pull request.

**Before the release pull request**

- [ ] The parity campaign on pwb-toolbox 0.1.54 is over (data host, `~/remeasure/parity0154`, ETA
      Tuesday 1 Dec) and every divergence is explained in `parity_0154_divergences.md`; the count
      goes into `CHANGELOG.md`. Nothing runs on the data host before then.
- [ ] `CLEANROOM.md` has a row for every module changed since 0.0.2. **Missing today**: the pull
      requests that touched `src/` without a row -- #28 (plots, tear sheets), #30, #31, #32, #36,
      #37, #38 (live daily run, IB), #51, #52, #53 (live daily run, currency policy). Their
      authors write the rows (sources consulted, decisions); none of these modules mirrors a
      backtrader one, but the journal is per module, with no exception.
- [ ] Reference benchmark: small case committed (`bench/small-mac-mini-20261129/`, done in the
      benchmark pull request); the wide case runs on the data host after the parity campaign
      (`tools/bench_wide_host.sh --check`, then without `--check`), results under
      `bench/wide-*` and in `docs/performance.md`. Whether 0.0.3 waits for the wide case is
      Édouard's call; the small case is enough to show nothing regressed.

**The release pull request** (`release/0.0.3`, from `main`)

- [ ] Version `0.0.3` in **both** `pyproject.toml` and `src/tradewind/__init__.py`
      (`__version__`); the tag guard reads the first, users read the second.
- [ ] `CHANGELOG.md`: the 0.0.3 section dated, the parity count filled in, nothing after #58
      left out (`git log v0.0.2..main --first-parent`).
- [ ] Optional, Édouard's call: the classifier `Development Status :: 1 - Planning` becomes
      `3 - Alpha` (the engine runs the catalogue).
- [ ] CI green on the pull request: tests 3.10 and 3.12, pandas 3, tear sheets, the `oracle`
      job (synthetic probes, reference benchmark small case: every scenario the same backtest
      on both engines), the corpus oracle's CI subset (40/40), and the **similarity** gate
      (`tools/similarity_gate.sh --control`: no range of 41 tokens or more outside the
      reviewed allow-list, and the planted copy caught). `main` at 59e5b4b: all green.
- [ ] Similarity review note: if the gate reports a new range, it is reviewed and the
      allow-list updated in its own pull request first (`spec/similarity-allowlist.md`);
      never widen the allow-list in the release pull request.

**End-to-end test, on the release commit, before the tag**

- [ ] On the Mac, outside 23:20-00:15, nothing else heavy running:

          python3 tools/release/e2e.py --tradewind-ref origin/release/0.0.3 --expect-version 0.0.3

      It builds the wheel from that commit and pwb-toolbox #98 (`origin/feat/load-futures`)
      from `~/dev/pwb/pwb-toolbox`, installs both in a throwaway venv under `/tmp` with the
      campaign's pinned dependencies and **without backtrader** (never in `~/pwb-paper`), and
      runs one real card per class through the papers harness: stocks, ETFs, forex, crypto
      (papers `main`), futures with one contract per root and futures with
      `{"root": ..., "ranks": (1, 2)}` (papers `feat/commodities-on-futures`). The four
      non-futures cards also run on backtrader in a second venv, same data, same day.
- [ ] `report.md` of the run: gate passed (every Tradewind run `ok`, no backtrader module
      loaded, Tradewind = backtrader within 1e-9 at every bar, version 0.0.3); the column
      against the catalogue's stored NAV read row by row -- a "to explain" row is explained
      in the pull request (data revision, toolbox change since the stored run, or the spot
      card the catalogue still stores for a futures card).
- [ ] The wheel's sha256 in `report.md` noted in the pull request.

**pwb-toolbox #98**

- [ ] Its `tradewind` extra becomes `tradewind>=0.0.3` (`tradewind.futures` and rank rules
      are not in 0.0.2) and its CI pin `TRADEWIND_REF` moves to the release commit (a
      separate decision because of the bit-for-bit parity tests). Merged **after** 0.0.3 is
      on PyPI, then pwb-toolbox 0.1.55 follows its own release checklist.
- [ ] Note for later: pwb-toolbox still lists `backtrader` in `install_requires`; the e2e
      installs it `--no-deps` to prove Tradewind runs without it. Dropping it is part of the
      engine switch (spec/12), not of 0.0.3.

**Tag and publish** (Édouard's go)

- [ ] Merge the release pull request; tag `v0.0.3` on the merge commit; push the tag.
- [ ] `release.yml`: `check`, `oracle`, `similarity`, `publish` green; PyPI shows 0.0.3; the
      wheel's sha256 on PyPI equals the CI artifact's.
- [ ] After publication, the same cases on what PyPI serves:

          python3 tools/release/e2e.py --tradewind "tradewind==0.0.3" --expect-version 0.0.3

- [ ] Card « Moteur de backtest : Tradewind »: the publication box ticked with a dated note.
