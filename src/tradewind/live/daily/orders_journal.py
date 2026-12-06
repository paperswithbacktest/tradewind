"""The orders journal of an IBKR run directory: ``ib_orders.jsonl`` (spec/07 § 7.4-7.5).

Append-only, one JSON object per line, flushed and fsynced at once. Record kinds:

* ``sent``     an order the runner placed: its id (``twd-DATE-NNNN``), IB's order id, the book
  symbol, IB's symbol, the quantity in IB's units and in the book's, the reference price;
* ``exec``     an execution of one of those orders on a forex pair (keyed by its execution id):
  the quantity and price in IB's units and in the book's;
* ``done``     an order IB reports done (completed orders, or a status replayed at the
  connection): status, filled quantity in IB's units, average price, IB's reason;
* ``opening``  written by the operator: a holding of a pair built outside the journal
  (``{"kind": "opening", "symbol": "EURUSD", "quantity": 20272}``);
* ``reset``    written by the operator: the pair's position at this point, whatever came
  before (``{"kind": "reset", "symbol": "EURUSD", "quantity": 0}``): the lines above it for
  that pair, unreadable ones included, no longer count.

Its one computed reading, ``fx_position``, is the position of a forex pair that IB does not
report and that its cash balance cannot give: the base currency's own pair (``EURUSD`` on an
account in EUR, whose EUR balance is the capital too).
"""

from __future__ import annotations

import datetime as _dt
import json
import os
import re
from dataclasses import dataclass, field

from .instruments import fx_pair

#: statuses of an order that is over at IB
DONE_STATUSES = frozenset({"Filled", "Cancelled", "ApiCancelled", "Inactive", "Rejected"})
_CORRUPT = "corrupt"
_SYMBOL = re.compile(r'"symbol"\s*:\s*"([A-Z]{6})"')


@dataclass
class FxReading:
    """The journal's view of one forex book symbol."""

    quantity: float = 0.0               # in the book's units
    known: bool = False                 # the journal has a record of the symbol
    unresolved: list[str] = field(default_factory=list)   # orders sent with no known outcome
    corrupt: list[int] = field(default_factory=list)      # journal lines unreadable that may concern it


class OrdersJournal:
    """``path``: the JSON-lines file (None: in memory only, for tests and read-only tools).

    A line that is not a JSON object (a torn write, a hand edit gone wrong) never stops the
    reading: it is kept as a ``corrupt`` marker with its line number (``corrupt``), and the
    pairs it may concern cannot be read until a ``reset`` line after it (``fx_position``). A
    last line without its line feed is taken when it is a JSON object."""

    def __init__(self, path: str | os.PathLike | None = None, fsync: bool = True):
        self.path = None if path is None else os.fspath(path)
        self.fsync = fsync
        self.records: list[dict] = []
        self.corrupt: list[dict] = []           # {"line": n, "symbol": the symbol it names or None, "text": ...}
        if self.path is not None and os.path.exists(self.path):
            with open(self.path, encoding="utf-8", errors="replace") as fh:
                for n, line in enumerate(fh, 1):
                    text = line.strip()
                    if not text:
                        continue
                    try:
                        rec = json.loads(text)
                    except ValueError:
                        rec = None
                    if isinstance(rec, dict):
                        self.records.append(rec)
                        continue
                    m = _SYMBOL.search(text)
                    bad = {"kind": _CORRUPT, "line": n, "symbol": m.group(1) if m else None, "text": text[:120]}
                    self.corrupt.append(bad)
                    self.records.append(bad)

    # -- writing -----------------------------------------------------------------------------
    def append(self, record: dict) -> dict:
        rec = dict(record)
        rec.setdefault("at", _dt.datetime.now(_dt.timezone.utc).isoformat(timespec="seconds"))
        self.records.append(rec)
        if self.path is not None:
            directory = os.path.dirname(self.path)
            if directory:
                os.makedirs(directory, exist_ok=True)
            with open(self.path, "a+b") as fh:
                fh.seek(0, os.SEEK_END)
                lead = b""
                if fh.tell() > 0:                   # a last line without its line feed: never glued to
                    fh.seek(-1, os.SEEK_END)        # the new record (it stays its own line)
                    if fh.read(1) != b"\n":
                        lead = b"\n"
                fh.seek(0, os.SEEK_END)
                fh.write(lead + (json.dumps(rec, sort_keys=True, default=str) + "\n").encode("utf-8"))
                fh.flush()
                if self.fsync:
                    os.fsync(fh.fileno())
        return rec

    # -- reading -----------------------------------------------------------------------------
    def of_kind(self, kind: str) -> list[dict]:
        return [r for r in self.records if r.get("kind") == kind]

    def sent(self) -> dict[str, dict]:
        """The ``sent`` records by the runner's id (the last one when an id repeats)."""
        return {r["id"]: r for r in self.of_kind("sent")}

    def sent_by_ib_id(self) -> dict[int, dict]:
        return {int(r["ib_order_id"]): r for r in self.of_kind("sent") if r.get("ib_order_id")}

    def exec_ids(self) -> set[str]:
        return {str(r["exec_id"]) for r in self.of_kind("exec")}

    def done_ids(self) -> set[str]:
        return {str(r["id"]) for r in self.of_kind("done")}

    def fx_position(self, symbol: str) -> FxReading:
        """The position of the forex book symbol ``symbol`` from the journal alone: the
        operator's ``opening`` lines plus, for each order sent on it, its executions -- or the
        filled quantity IB gave when it reported the order done, when that is more."""
        pair = fx_pair(symbol)
        out = FxReading()
        recs = self.records
        for i in range(len(recs) - 1, -1, -1):      # the last reset: what is above it no longer counts
            if recs[i].get("kind") == "reset" and recs[i].get("symbol") == symbol:
                out.known = True
                out.quantity = float(recs[i].get("quantity", 0.0))
                recs = recs[i + 1:]
                break
        out.corrupt = [int(r["line"]) for r in recs if r.get("kind") == _CORRUPT and r.get("symbol") in (None, symbol)]
        mine = [r for r in recs if r.get("symbol") == symbol]
        sent = {str(r["id"]): r for r in mine if r.get("kind") == "sent"}
        for r in mine:
            if r.get("kind") == "opening":
                out.known = True
                out.quantity += float(r.get("quantity", 0.0))
        execs: dict[str, list[dict]] = {}
        for r in mine:
            if r.get("kind") == "exec":
                execs.setdefault(str(r.get("id", "")), []).append(r)
        done = {str(r["id"]): r for r in mine if r.get("kind") == "done"}
        for oid in sorted(set(sent) | set(execs) | set(done)):
            out.known = True
            got = execs.get(oid, [])
            q_book = sum(float(e["quantity"]) for e in got)
            q_ib = sum(float(e["ib_quantity"]) for e in got)
            d = done.get(oid)
            if d is not None:
                filled = abs(float(d.get("filled", 0.0) or 0.0))
                sign = -1.0 if float((sent.get(oid) or d).get("ib_quantity", 1.0)) < 0 else 1.0
                if filled > abs(q_ib) + 1e-9:
                    px = float(d.get("avg_price", 0.0) or 0.0) or _ib_price(sent.get(oid), pair)
                    if pair is not None and px > 0:
                        q_book = pair.book_quantity(sign * filled, px)
                    elif pair is not None and not pair.inverted:
                        q_book = sign * filled
                    else:
                        out.unresolved.append(oid)  # an inverted pair's fill without a price
                        continue
                out.quantity += q_book
                continue
            whole = abs(float((sent.get(oid) or {}).get("ib_quantity", 0.0)))
            if oid in sent and abs(q_ib) + 0.5 < whole:
                out.unresolved.append(oid)          # sent, not (fully) executed, not reported done
            out.quantity += q_book
        return out


def _ib_price(sent: dict | None, pair) -> float:
    """IB's price of a pair from a ``sent`` record's reference (the book's price)."""
    if not sent or pair is None:
        return 0.0
    p = float(sent.get("price", 0.0) or 0.0)
    if p <= 0:
        return 0.0
    return 1.0 / p if pair.inverted else p


__all__ = ["DONE_STATUSES", "FxReading", "OrdersJournal"]
