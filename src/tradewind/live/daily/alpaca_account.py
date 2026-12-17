"""``AlpacaAccount``: the daily run on an Alpaca **paper** account (experimental).

Same four calls as ``KrakenAccount`` and ``IBPaperAccount`` (``settle``, ``snapshot``,
``place``, ``close``), through ``AlpacaAdapter``. Written from Alpaca's public documentation
(see ``tradewind.live.alpaca``); never run against the real broker.

**Paper only.** The account is built on the paper endpoint and refuses an adapter that is armed
for production: the command line has no option for it. ``send=False`` (propose) reads the
account and never posts an order.

Orders: a whole number of shares is a market-on-open order (``MKT``, ``OPG``: it fills in the
opening auction, as a backtest assumes; Alpaca queues one sent after 19:00 ET for the next
open and rejects one sent between 09:28 and 19:00 ET). A fractional quantity can only be a
market ``DAY`` order at Alpaca: it is sent as such and fills when the market is open, not in
the auction (``lot: 1`` in the meta-portfolio avoids it). A crypto symbol (``--alpaca-crypto``
or ``BASE/QUOTE``) is a market ``GTC`` order. Sells go first.
"""

from __future__ import annotations

import datetime as _dt
import math

from ..adapter import AdapterError
from ..alpaca import AlpacaAdapter, norm
from ..guards import RiskLimits
from ..messages import OrderRequest
from .aggregate import ProposedOrder
from .brokers import Fill, Snapshot, _previous_weekday

#: Alpaca crypto, tier 1 taker fee (docs: "Crypto Trading"); US equities are commission-free
CRYPTO_TAKER_FEE = 0.0025


class AlpacaAccount:
    kind = "alpaca"

    def __init__(self, *, send: bool = False, allowed: list[str] | None = None,
                 max_order_notional: float | None = None, crypto: list[str] | None = None,
                 adapter: AlpacaAdapter | None = None, environ=None, state_path: str | None = None):
        self.send = bool(send)
        if max_order_notional is not None and not (math.isfinite(max_order_notional) and max_order_notional >= 0):
            raise AdapterError(f"max_order_notional {max_order_notional!r} is not a usable limit")
        self.max_order_notional = max_order_notional
        self.allowed = None if allowed is None else {a.upper() for a in allowed}
        self.crypto = {c.upper() for c in (crypto or [])}
        self.adapter = adapter or AlpacaAdapter(live=False, limits=RiskLimits(), environ=environ,
                                                state_path=state_path)
        if self.adapter.armed or self.adapter.live_requested:
            raise AdapterError("the daily run trades Alpaca paper accounts only (live=True is refused)")
        self.adapter.connect()
        self.account = "ALPACA-PAPER"
        self._fills: list[Fill] = []

    @property
    def mode(self) -> str:
        return "paper (experimental)" if self.send else "propose (read-only)"

    def currency_info(self) -> dict:
        return {"currency": "USD", "published": 1.0, "fallback": None}

    def set_fx(self, rate: float) -> None:
        pass

    def _is_crypto(self, symbol: str) -> bool:
        return "/" in symbol or symbol.upper() in self.crypto

    def _alpaca_symbol(self, symbol: str) -> str:
        """Alpaca's name of a book symbol: ``BTC`` -> ``BTC/USD`` for a declared crypto."""
        if "/" in symbol or symbol.upper() not in self.crypto:
            return symbol
        return f"{symbol.upper()}/USD"

    def _book_name(self, alpaca_symbol: str, known) -> str:
        n = norm(alpaca_symbol)
        for cand in dict.fromkeys((alpaca_symbol, n, n.removesuffix("USD"))):
            if cand in known:
                return cand
        return n[:-3] if n.endswith("USD") and n[:-3].upper() in self.crypto else alpaca_symbol

    # -- the four calls --------------------------------------------------------------------
    def settle(self, date: str, opens: dict[str, float], closes: dict[str, float]) -> list[Fill]:
        """The executions since the day after the previous weekday session (00:00 UTC)."""
        day = _dt.date.fromisoformat(date[:10])
        start = _previous_weekday(day) + _dt.timedelta(days=1)
        since = int(_dt.datetime(start.year, start.month, start.day, tzinfo=_dt.timezone.utc).timestamp())
        known = set(opens) | set(closes)
        # a restart without a state file cannot tie fills to our ids: only ours are listed
        fills = []
        for f in self.adapter.fetch_fills_since(since * 1_000_000_000):
            sym = self._book_name(f.symbol, known)
            fills.append(Fill(sym, f.quantity, f.price, float(opens.get(sym, f.price)), f.commission, f.exec_id))
        self._fills = fills
        return fills

    def snapshot(self, closes: dict[str, float] | None = None) -> Snapshot:
        closes = closes or {}
        cash, equity = self.adapter.fetch_account()
        known = set(closes)
        positions: dict[str, float] = {}
        for sym, q, _avg in self.adapter.fetch_positions():
            name = self._book_name(sym, known)
            positions[name] = positions.get(name, 0.0) + q
        working = []
        for o in self.adapter.fetch_open_orders():
            working.append((self._book_name(o.symbol, known), o.quantity - math.copysign(o.filled, o.quantity)))
        return Snapshot(cash=float(cash or 0.0), nav=float(equity or 0.0), positions=positions,
                        fills=list(self._fills), open_orders=working, account=self.account, currency="USD",
                        base_currency="USD", fx_rate=1.0, nav_base=float(equity or 0.0))

    def request(self, client_id: str, order: ProposedOrder) -> OrderRequest:
        sym = self._alpaca_symbol(order.symbol)
        if self._is_crypto(order.symbol):
            return OrderRequest(client_id, sym, order.quantity, "MKT", tif="GTC")
        whole = float(order.quantity) == int(order.quantity)
        return OrderRequest(client_id, sym, order.quantity, "MKT", tif="OPG" if whole else "DAY")

    def place(self, orders: list[ProposedOrder], date: str) -> list[dict]:
        if not self.send:
            raise AdapterError("this account was opened read-only (propose mode): nothing is sent")
        stamp = date.replace("-", "")
        out = []
        for i, o in sorted(enumerate(orders, 1), key=lambda io: (io[1].quantity > 0, io[0])):
            cid = f"twa-{stamp}-{i:04d}"
            row = {"id": cid, "symbol": o.symbol, "quantity": o.quantity, "status": "", "reason": ""}
            out.append(row)
            reason = ""
            if self.allowed is not None and o.symbol.upper() not in self.allowed:
                reason = f"{o.symbol} is not in the allowed symbols"
            elif self.max_order_notional is not None and o.notional > self.max_order_notional:
                reason = f"notional {o.notional:,.2f} USD over max_order_notional {self.max_order_notional:,.2f}"
            elif not (o.price > 0 and math.isfinite(o.price)):
                reason = "no reference price"
            elif not (math.isfinite(o.quantity) and o.quantity):
                reason = "an order of no (or an unusable) quantity"
            if reason:
                row.update(status="refused", reason=reason)
                continue
            r = self.adapter.submit(self.request(cid, o))
            row.update(status=r["status"], reason=r["reason"], txid=r["broker_id"])
        by_id = {r["id"]: r for r in out}
        return [by_id[f"twa-{stamp}-{i:04d}"] for i in range(1, len(orders) + 1)]

    def estimated_commission(self, order: ProposedOrder) -> float:
        return order.notional * CRYPTO_TAKER_FEE if self._is_crypto(order.symbol) else 0.0

    def close(self) -> None:
        self.adapter.disconnect()


__all__ = ["AlpacaAccount"]
