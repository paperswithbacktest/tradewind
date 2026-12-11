"""The daily paper-trading run of a meta-portfolio (``python -m tradewind.live.daily``).

Every evening after the US close: each strategy of the meta-portfolio runs in signal mode up
to the last close and gives its target book (``providers``, ``books``); the books are summed
at the meta-portfolio's weights and leverage, capped, rounded to lots and compared with the
account (``aggregate``); the orders are proposed, and placed only on request
(``runner``) on a simulated account or an IBKR **paper** account (``brokers``) or a Kraken spot account in validation mode (``KrakenAccount``); the day is
tracked against the backtest (``tracking``), and the shorts' borrow fee and availability are
reported (``borrow``). The monthly price datasets can be completed up
to the last close from IB (``ib_prices``, one read-only connection of the run's own) and from the
PWB data API (``pwb_source``) or another daily-bars source (``sources``, ``fresh``). Guide:
``docs/live-paper.md``.

Nothing here is imported by the backtest engine, and nothing needs more than numpy and
pandas until an IBKR account (``ib_async``), a plot (matplotlib), a YAML file (PyYAML) or a
catalogue strategy (pwb-toolbox, in its own environment) is asked for.
"""

from .aggregate import Plan, ProposedOrder, plan_day
from .books import BookRecorder, SleeveBook, record_books
from .borrow import AutoBorrowSource, HubBorrowSource, IBShortableSource, borrow_report
from .brokers import IBPaperAccount, KrakenAccount, SimAccount, ibkr_tiered_commission
from .fxpolicy import FxBook, FxPolicy, ShortRates, apply_fx_policy
from .meta import MetaPortfolio, Sleeve
from .providers import EngineProvider, PwbProvider, ReplayProvider
from .runner import DailyRunner, DayReport, StaleData, last_session
from .tracking import Journal, track_day

__all__ = [
    "AutoBorrowSource",
    "BookRecorder",
    "DailyRunner",
    "DayReport",
    "EngineProvider",
    "FxBook",
    "FxPolicy",
    "HubBorrowSource",
    "IBPaperAccount",
    "IBShortableSource",
    "Journal",
    "KrakenAccount",
    "MetaPortfolio",
    "Plan",
    "ProposedOrder",
    "PwbProvider",
    "ReplayProvider",
    "ShortRates",
    "SimAccount",
    "Sleeve",
    "SleeveBook",
    "StaleData",
    "apply_fx_policy",
    "borrow_report",
    "ibkr_tiered_commission",
    "last_session",
    "plan_day",
    "record_books",
    "track_day",
]
