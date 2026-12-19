# Releasing Tradewind

A release is a tag `vX.Y.Z` on `main`: `.github/workflows/release.yml` checks it (tag = version,
clean-room guard, ruff, pytest, build, `twine check`, the wheel in an empty venv), runs the
oracle probes and the similarity gate, then publishes to PyPI through trusted publishing. No
one uploads by hand (no `twine upload`), and nothing is tagged without the maintainer's go. If
`release.yml` fails, nothing is worked around: read the log, fix on `main`, tag again only with a
new go.

## Procedure followed for 0.2.1 and 0.2.2

1. **Release pull request** (`release/X.Y.Z`, from `origin/main`, nothing else in it):
   - the version in **both** `pyproject.toml` and `src/tradewind/__init__.py` (`__version__`):
     the tag guard reads the first, users read the second; search the tree for the previous
     version number to catch any other occurrence;
   - `CHANGELOG.md`: a section `## X.Y.Z (date)` (the text is proposed in the pull request that
     brought the change, and states the honest label: what is validated, and against what);
   - this file, if the procedure changed.
2. **CI green** on the pull request (tests 3.10 and 3.12, pandas 3, tear sheets, `oracle`,
   corpus oracle subset, similarity gate). Merge with a squash. Never widen the similarity
   allow-list in the release pull request (`spec/similarity-allowlist.md`).
3. **Tag**: an annotated tag on the merge commit, pushed (this starts `release.yml`):

       git tag -a vX.Y.Z -m "Tradewind X.Y.Z" <merge commit>
       git push origin vX.Y.Z

4. **Watch** `release.yml` to the end (`gh run watch`): `check`, `oracle`, `similarity`,
   `publish` green.
5. **Verify PyPI**: `https://pypi.org/project/tradewind/X.Y.Z/` exists; in a new venv,
   `pip install tradewind==X.Y.Z`, then check `__version__`, import every connector module,
   run a minimal backtest, and exercise each broker adapter that can be exercised **on a fixture
   transport only** (paper or practice mode; never a network call with a credential). The
   production lock must refuse without both `live=True` and the `TRADEWIND_<BROKER>_LIVE=1`
   variable.
6. **GitHub release** `vX.Y.Z` with the CHANGELOG section as its text (check whether the
   workflow created it).
7. **Notes**: the Notion cards of the engine and of the live sessions get a dated paragraph
   (published version, links, what is not validable without an account); statuses are not
   changed.

## Extra checks for a release that changes the backtest engine

These were the checks of 0.0.3 (engine releases); they still apply when the backtest results
could change.

- The parity campaign against the current pwb-toolbox is over and every divergence is explained.
- `CLEANROOM.md` has a row for every module changed since the previous release.
- The end-to-end test on the release commit, before the tag, on the Mac, nothing else heavy
  running:

      python3 tools/release/e2e.py --tradewind-ref origin/release/X.Y.Z --expect-version X.Y.Z

  It builds the wheel, installs it in a throwaway venv **without backtrader**, and runs one real
  card per class through the papers harness; its `report.md` must show every Tradewind run `ok`,
  no backtrader module loaded, Tradewind = backtrader within 1e-9 at every bar.
- After publication, the same cases on what PyPI serves:

      python3 tools/release/e2e.py --tradewind "tradewind==X.Y.Z" --expect-version X.Y.Z

- pwb-toolbox: its `tradewind` extra and CI pin move in their own pull request, after the version
  is on PyPI.
