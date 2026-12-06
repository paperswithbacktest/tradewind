"""The orders journal of an IBKR run directory: ``ib_orders.jsonl`` (spec/07 § 7.4-7.5).

Append-only, one JSON object per line, flushed and fsynced at once. Record kinds:

* ``sent``     an order the runner placed: its id (``twd-DATE-NNNN``), IB's order id, the book
  symbol, IB's symbol, the quantity in IB's units and in the book's, the reference price;
* ``exec``     an execution of one of those orders on a forex pair (keyed by its execution id):
  the quantity and price in IB's units and in the book's;
* ``done``     an order IB reports done (completed orders, or a status replayed at the
  connection): status, filled quantity in IB's units, average price, IB's reason;
* ``opening``  written by the operator: a holding of a pair built outside the journal
  (``{"kind": "opening", "symbol": "EURUSD", "quantity": 20272}``).

Its one computed reading, ``fx_position``, is the position of a forex pair that IB does not
report and that its cash balance cannot give: the base currency's own pair (``EURUSD`` on an
account in EUR, whose EUR balance is the capital too).
"""

from __future__ import annotations

import datetime as _dt
import json
import os
from dataclasses import dataclass, field

from .instruments import fx_pair

#: statuses of an order that is over at IB
DONE_STATUSES = frozenset({"Filled", "Cancelled", "ApiCancelled", "Inactive"})


@dataclass
class FxReading:
    """The journal's view of one forex book symbol."""

    quantity: float = 0.0               # in the book's units
    known: bool = False                 # the journal has a record of the symbol
    unresolved: list[str] = field(default_factory=list)   # orders sent with no known outcome


class OrdersJournal:
    """``path``: the JSON-lines file (None: in memory only, for tests and read-only tools)."""

    def __init__(self, path: str | os.PathLike | None = None, fsync: bool = True):
        self.path = None if path is None else os.fspath(path)
        self.fsync = fsync
        self.records: list[dict] = []
        if self.path is not None and os.path.exists(self.path):
            with open(self.path, encoding="utf-8") as fh:
                for line in fh:
                    if not line.endswith("\n"):
                        break                       # a torn last line (a crash mid-write)
                    line = line.strip()
                    if line:
                        self.records.append(json.loads(line))

    # -- writing -----------------------------------------------------------------------------
    def append(self, record: dict) -> dict:
        rec = dict(record)
        rec.setdefault("at", _dt.datetime.now(_dt.timezone.utc).isoformat(timespec="seconds"))
        self.records.append(rec)
        if self.path is not None:
            directory = os.path.dirname(self.path)
            if directory:
                os.makedirs(directory, exist_ok=True)
            with open(self.path, "a", encoding="utf-8") as fh:
                fh.write(json.dumps(rec, sort_keys=True, default=str) + "\n")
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
        sent = {i: r for i, r in self.sent().items() if r.get("symbol") == symbol}
        for r in self.of_kind("opening"):
            if r.get("symbol") == symbol:
                out.known = True
                out.quantity += float(r.get("quantity", 0.0))
        execs: dict[str, list[dict]] = {}
        for r in self.of_kind("exec"):
            if r.get("symbol") == symbol:
                execs.setdefault(str(r.get("id", "")), []).append(r)
        done = {str(r["id"]): r for r in self.of_kind("done") if r.get("symbol") == symbol}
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
