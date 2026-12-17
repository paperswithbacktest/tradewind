# FIX, generic (4.2, 4.4, FIXT 1.1 / 5.0 SP2)

!!! warning "Experimental: tested on fixtures, not proven in real"
    `tradewind.live.fix.FixAdapter` and `tradewind.live.fixwire` were written from the public FIX
    specification as mirrored by OnixS's FIX dictionary (read on 2026-12-15, pages listed in
    `CLEANROOM.md`) and tested **only** on exchanges written by hand from it
    (`tests/test_fixwire.py`, `tests/test_live_fix.py`). They have never talked to a broker or an
    exchange. A counterparty's own certification is the real test, and it is by contract: nothing
    here replaces it.

FIX is a stateful session over a link, not a request and answer API. Tradewind brings the
**encoding** and the **session layer**; the **link** is yours: you give the adapter an object that
moves bytes (a TCP or TLS socket, a VPN line, a vendor gateway). No socket is opened by Tradewind
and no FIX engine is depended on.

```python
from tradewind.live.fix import FixAdapter

class MyLink:                                  # built on your socket / TLS / gateway, in your code
    environment = "paper"                      # "paper" (a test or certification session) or "live"
    def open(self) -> None: ...                # connect; may be called again after close()
    def send(self, data: bytes) -> None: ...   # write; ConnectionError if the link is gone
    def receive(self, timeout: float) -> bytes: ...   # what arrived, b"" if nothing; ConnectionError if closed
    def close(self) -> None: ...

adapter = FixAdapter(MyLink(), begin_string="FIX.4.4", sender="MYFIRM", target="THEBROKER",
                     heart_bt_int=30, store_path="state/fix.json",
                     account=lambda: (cash, equity, [("AAPL", 100.0, 180.5)]))
adapter.connect()                              # Logon; refuses "live" without both keys
```

`FIX_USERNAME` and `FIX_PASSWORD` (optional) are read from the environment and go in the
`Logon` of FIX 4.4 and FIXT 1.1 (`Username` 553, `Password` 554). The FIX 4.2 `Logon` has no such
field: with a password in the environment and `begin_string="FIX.4.2"` the adapter refuses to
start rather than drop it. They are never in the adapter's or the session config's `repr`, a log line or the state file, and are
scrubbed from the text a counterparty sends back.

**Paper by default.** `"live"` as `environment` is refused unless the adapter is built with
`live=True` **and** `TRADEWIND_FIX_LIVE=1` is in the environment, and nothing is opened before the
check. The adapter cannot know that a link you call `"paper"` is one: that is your word, and
there is in general no public FIX paper environment.

## The session (`tradewind.live.fixwire`)

| | |
|---|---|
| Messages | `A` Logon (`98`, `108` HeartBtInt, `141` ResetSeqNumFlag, `553`/`554`; `1137` DefaultApplVerID = `9` for FIX 5.0 SP2 on FIXT.1.1), `0` Heartbeat, `1` TestRequest, `2` ResendRequest, `4` SequenceReset (gap fill and reset), `3` Reject, `5` Logout |
| Encoding | `8`, `9`, `35` first; `10` last. `BodyLength` and `CheckSum` (sum of the bytes up to the checksum field, modulo 256, three digits) are computed, and checked on every message received |
| Heartbeats | one after HeartBtInt of silence on our side; a TestRequest after HeartBtInt plus a transmission slack without data (the greater of 1 s and 20 %, `SessionConfig.slack`); no Heartbeat after it: the link is considered lost and the adapter logs on again (`reconnect_every`) |
| Sequence numbers | too high: ResendRequest from the expected number to infinity (`0`), the later messages are discarded until the gap is filled; too low without `PossDupFlag`: Logout with the reason and the session ends for good; too low with it: a duplicate, ignored |
| Resend (what we serve) | application messages again with `PossDupFlag=Y` and `OrigSendingTime`; administrative messages and runs of them replaced by one gap fill (`GapFillFlag=Y`, `NewSeqNo` = the highest plus one); messages older than `resend_max_age` (300 s) gap-filled |
| Logout | ours: wait for the confirmation, then close. Theirs: confirm, do not hang up first; with a gap, ask for the resend first |
| Numbers kept | in memory, or in a JSON file with `store_path` (the application messages sent, **no password**). After a restart, an `ExecutionReport` for an order of an earlier run is followed only if the adapter also has a `state_path` (it maps `ClOrdID` to the engine's id): give both |

**A lost order is never resent.** If a counterparty asks for a resend that covers a
`NewOrderSingle`, it is gap-filled (the specification lets a sender skip application messages),
unless `resend_orders=True`: an order the adapter reported `UNCONFIRMED` must not appear later.

## Orders

| | |
|---|---|
| Types | market `1`, limit `2`, stop `3`, stop limit `4` (`MOC` is not offered) |
| Time in force | `DAY` `0`, `GTC` `1`, `OPG` `2`, `GTD` `6` with `ExpireTime` (126) |
| Side | `1` buy, `2` sell (never a short-sell code: the locate is yours) |
| Fields | `ClOrdID` (11, derived from the engine's id and kept in the state file), `HandlInst` (21, sent as `1` only in 4.2, where it is required; `hand_inst=` sets it elsewhere), `Account` (1, `account_id=`), `Symbol`, `Side`, `TransactTime`, `OrderQty`, `OrdType`, `Price`, `StopPx`, `TimeInForce` |
| Cancel | `OrderCancelRequest`: `OrigClOrdID`, a new `ClOrdID`, `OrderID` when known, `Symbol`, `Side`, `TransactTime`, `OrderQty`; an `OrderCancelReject` is a notice |
| Acknowledgement | the first `ExecutionReport` for the `ClOrdID`; none within `ack_timeout` (10 s): the order is **ambiguous**, looked up after logging on again, never sent twice, `UNCONFIRMED` when not found |
| Executions | `ExecType` `F` (4.4, 5.0) or `1`/`2` (4.2) with `LastQty`/`LastShares` and `LastPx`; trade cancel and trade correct (`ExecTransType` `1`/`2`, `ExecType` `G`/`H`) change nothing and are notices |
| Statuses | `OrdStatus` `0 A 6 E` working, `1` partial, `2` filled, `4` canceled, `3 C` expired, `8` rejected (with `OrdRejReason` and `Text`); anything else (stopped, suspended, restated, calculated, replaced) is a notice and the order is left as it was |
| Commission | **not read**: executions carry `0.0`; reconcile with the broker's statement |

Account, cash and positions are not read over FIX: pass `account=` a function returning
`(cash, equity, [(symbol, quantity, average cost), ...])` from wherever you have them, or the
snapshot has none. There is no daily run (`--broker fix`).

## What to check on a real session

- **BodyLength and CheckSum** decode the three sample messages printed on the FIX 4.4 pages
  (Logon, ResendRequest, SequenceReset; `tests/test_fixwire.py`); the counterparty's own
  reading is still to be seen;
- the timing the specification leaves to "some reasonable transmission time" and your
  counterparty's own heartbeat, session window and reset rules (a daily `reset_on_logon=True`);
- which tags your counterparty requires or rejects on `NewOrderSingle` (`Currency`, `ExDestination`,
  `Account`, a `SecurityID`) and the case of its `OrdRejReason` codes: `account_id=` and `hand_inst=`
  are the only knobs;
- whether it sends `ExecType` `F` or `1`/`2` for fills in 4.4, and what `LastQty` a status
  report (`I`) carries;
- the treatment of `Logon` with `NextExpectedMsgSeqNum` (789): **not used**;
- unsolicited cancels, replaces (`G`), `BusinessMessageReject` (`j`): not handled (a notice).

## What it does not cover

- The **acceptor** side (receiving a Logon); order replace (`G`), lists, multileg, allocations,
  market data, drop copy, positions (`RequestForPositions`), `BusinessMessageReject`.
- Encryption inside FIX (`EncryptMethod` is `0`), signatures, `RawData` logons: TLS and VPN are
  your transport's.
- Platforms built on FIX (Bloomberg EMSX, Trading Technologies, Wolverine, Clear Street, SS&C
  Eze): each is this adapter plus its own session window and tag dialect, written when a user
  with the account and the counterparty's specification asks (see [brokers](../brokers.md)).
